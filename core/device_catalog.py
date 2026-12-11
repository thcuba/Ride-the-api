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
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from adapters.base.models import DeviceCapability
from core.safety import CommandDenied, get_safety_gate

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from datetime import datetime
    from pathlib import Path

    from core.device_profile import DeviceProfile

logger = logging.getLogger(__name__)

# State fields worth persisting between restarts: capabilities and identity, not live values
# (a value from ten minutes ago is worse than no value at all).
PERSISTED_FIELDS = ("name", "model", "vendor", "protocol", "capabilities", "profile_id")


class CommandOutcome(StrEnum):
    """Perche' un comando e' andato o non e' andato.

    Un consumatore deve poter distinguere "il dispositivo e' spento" da "questo comando non e'
    supportato" da "non c'e' nessuno che lo sappia mandare": con un solo booleano sono la stessa
    cosa, e un'automazione non puo' decidere se riprovare.
    """

    OK = "ok"
    UNKNOWN_DEVICE = "unknown_device"
    NO_HANDLER = "no_handler"
    NOT_SUPPORTED = "not_supported"
    OFFLINE = "offline"
    REFUSED = "refused"
    TIMEOUT = "timeout"
    ERROR = "error"


@dataclass
class DeviceEvent:
    """Un fatto puntuale: il ciclo e' finito, la porta si e' aperta.

    Lo stato risponde a "com'e' adesso"; un evento a "e' successo". Come stato, un evento si perde.
    """

    device_id: str
    kind: str
    data: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)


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
    command_handler: Callable[[str, Any], Any] | None = None
    # Il profilo da cui questo dispositivo e' stato dichiarato, se ne ha uno: e' cio' che
    # permette al preflight di dire "questo dispositivo ha una regola" invece di indovinarlo.
    profile_id: str = ""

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
            "profile_id": self.profile_id,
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
        self._subscribers: list[Callable[[DeviceEvent], None]] = []
        self._events: list[DeviceEvent] = []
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
                elif hasattr(device, key) and key != "device_id" and getattr(device, key) != value:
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

    def upsert_from_profile(
        self,
        profile: DeviceProfile,
        command_handler: Callable[[str, Any], Any] | None = None,
    ) -> RegisteredDevice:
        """Register a device from its declared profile, and install its safety rule.

        Da qui in poi il dispositivo ha un profilo, una regola e — se dichiara ``cycles`` — uno
        storico, senza che nessuno abbia scritto una riga di Python per lui. Il handler resta
        opzionale: un profilo descrive anche un dispositivo che non sappiamo ancora comandare, e
        in quel caso il catalogo risponde ``no_handler`` invece di fingere.
        """
        device = self.upsert(
            profile.id,
            name=profile.name or profile.id,
            model=profile.model,
            vendor=profile.vendor,
            protocol=profile.protocol or profile.connector,
            capabilities=list(profile.capabilities),
            profile_id=profile.id,
            command_handler=command_handler,
        )
        rule = profile.combined_rule()
        if rule is not None:
            get_safety_gate().register(profile.id, rule)
        return device

    def record_cycle(  # noqa: PLR0913 - a cycle record is naturally wide
        self,
        device_id: str,
        *,
        started_at: float = 0.0,
        program: str = "",
        outcome: str = "",
        energy: float | None = None,
        event_kind: str = "cycle_done",
        **detail: Any,
    ) -> dict[str, Any]:
        """Store a finished cycle and emit the event that says it happened.

        Le due cose vanno insieme: chi legge lo storico vuole il dettaglio, chi aspetta un
        evento vuole sapere *adesso*. Emettere l'evento qui significa che ogni connettore che
        registra un ciclo lo ottiene senza doversene ricordare.
        """
        from core.cycle_history import CycleRecord, get_cycle_store  # noqa: PLC0415

        record = CycleRecord(
            device_id=device_id,
            started_at=started_at,
            program=program,
            outcome=outcome,
            energy=energy,
            detail=dict(detail),
        )
        get_cycle_store().record(record)
        self.emit_event(
            device_id,
            event_kind,
            program=program,
            outcome=outcome,
            energy=energy,
            duration=record.duration,
            **detail,
        )
        return record.to_dict()

    def cycles(self, device_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """The stored history, newest last. Empty when nothing declared a cycle store."""
        from core.cycle_history import get_cycle_store  # noqa: PLC0415

        return get_cycle_store().cycles(device_id, limit=limit)

    # ── read ─────────────────────────────────────────────────────────────────────────────

    def get(self, device_id: str) -> RegisteredDevice | None:
        with self._lock:
            return self._devices.get(device_id)

    def all(self) -> list[RegisteredDevice]:
        with self._lock:
            return list(self._devices.values())

    def snapshot(self) -> list[dict[str, Any]]:
        return [device.to_dict(include_handler=True) for device in self.all()]

    def command(
        self,
        device_id: str,
        command: str,
        value: Any = None,
        *,
        defer_until: datetime | None = None,
    ) -> tuple[CommandOutcome, str]:
        """Send a command through whatever handler the device's connector installed.

        Il handler puo' rispondere ``True``/``False`` o direttamente un ``CommandOutcome``: chi sa
        dire *perche'* ha fallito lo dice, gli altri ottengono un esito generico.

        Prima di arrivare al handler il comando passa dal gate dichiarativo
        (``core/safety.py``): un dispositivo senza regola passa invariato, uno con una
        regola vede solo i valori che qualcuno ha dichiarato validi per quel modello.

        ``defer_until`` e' il momento in cui il comando verra' davvero eseguito: la finestra
        di silenzio e l'inibizione vengono giudicate *allora*, non adesso, altrimenti un
        comando programmato per le 07:00 verrebbe accettato alle 23:00 e partirebbe comunque
        nel cuore della notte. Un comando esente (stop, pause) non viene mai rimandato.
        """
        device = self.get(device_id)
        if device is None:
            return CommandOutcome.UNKNOWN_DEVICE, "unknown device"
        if device.command_handler is None:
            return CommandOutcome.NO_HANDLER, "device has no command handler"
        try:
            value = _gate_value(
                device_id, command, value, now=defer_until, state=device.state or None
            )
        except CommandDenied as exc:
            logger.warning("Device catalog: command %r on %s denied: %s", command, device_id, exc)
            # ``reason`` e' il testo che *noi* abbiamo scritto nella regola; ``str(exc)``
            # includerebbe anche il prefisso della regola ed e' comunque una stringa
            # derivata dall'eccezione: al consumatore va il motivo dichiarato, non l'oggetto.
            return CommandOutcome.REFUSED, exc.reason
        try:
            raw = device.command_handler(command, value)
        except TimeoutError as exc:
            logger.warning(
                "Device catalog: command %r on %s timed out: %s", command, device_id, exc
            )
            # Il testo dell'eccezione resta nel log: al consumatore serve la categoria,
            # non i dettagli interni di chi ha smesso di rispondere.
            return CommandOutcome.TIMEOUT, "timeout"
        except Exception as exc:  # noqa: BLE001 - a handler must not take the API down
            logger.warning("Device catalog: command %r on %s failed: %s", command, device_id, exc)
            # Un messaggio d'eccezione imprevista puo' portare path, host o credenziali
            # di un URL: il dettaglio va nel log, altrimenti finisce nel payload API.
            return CommandOutcome.ERROR, "command failed"
        return _normalise_outcome(raw)

    # ── events ───────────────────────────────────────────────────────────────────────────

    def subscribe(self, callback: Callable[[DeviceEvent], None]) -> None:
        """Whoever wants to know when something happens subscribes here."""
        with self._lock:
            self._subscribers.append(callback)

    def emit_event(self, device_id: str, kind: str, **data: Any) -> DeviceEvent:
        """Record a punctual fact and tell the subscribers. A failing subscriber is not fatal."""
        event = DeviceEvent(device_id=device_id, kind=kind, data=data)
        with self._lock:
            self._events.append(event)
            del self._events[:-200]
            subscribers = list(self._subscribers)
        logger.info("Device catalog: event %s from %s %s", kind, device_id, data or "")
        for callback in subscribers:
            try:
                callback(event)
            except Exception:  # noqa: BLE001
                logger.exception("Device catalog: event subscriber failed")
        return event

    def recent_events(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            selected = self._events[-limit:]
        return [
            {
                "device_id": event.device_id,
                "kind": event.kind,
                "data": event.data,
                "timestamp": event.timestamp,
            }
            for event in selected
        ]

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


def _gate_value(
    device_id: str,
    command: str,
    value: Any,  # noqa: ANN401
    *,
    now: datetime | None = None,
    state: Mapping[str, Any] | None = None,
) -> Any:  # noqa: ANN401
    """Pass a command's value through the device's declared rule, if it has one.

    A scalar value is wrapped so the gate sees the same shape whether the command
    carries ``{"siid": 2}`` or a bare ``40``; what comes back is the canonical copy,
    so a handler receives only keys a rule has read.
    """
    rule = get_safety_gate().get_rule(device_id)
    if rule is None:
        return value
    params = value if isinstance(value, dict) else {"value": value}
    canonical = get_safety_gate().check(device_id, params, command=command, now=now, state=state)
    if isinstance(value, dict):
        return canonical
    return canonical.get("value")


def _normalise_outcome(raw: Any) -> tuple[CommandOutcome, str]:
    """Un handler puo' dire quanto vuole; qui si riduce a un esito e a un messaggio."""
    if isinstance(raw, CommandOutcome):
        return raw, str(raw)
    if isinstance(raw, tuple) and len(raw) == 2:  # noqa: PLR2004
        outcome, message = raw
        if isinstance(outcome, CommandOutcome):
            return outcome, str(message)
        return (CommandOutcome.OK if outcome else CommandOutcome.REFUSED), str(message)
    return (CommandOutcome.OK, "sent") if raw else (CommandOutcome.REFUSED, "refused")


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
