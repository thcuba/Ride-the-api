"""Devices that already speak to something else — we borrow what it knows.

A washing machine whose protocol is not ours to reimplement (Haier through the ``haismart``
integration, or any other), an appliance whose integration already works: it is a shame to write a
second protocol implementation and a second set of bugs.

So this connector asks Home Assistant what those entities are, and brings them into the catalog
with standard names. Commands go back as Home Assistant service calls.

The mapping is **explicit data**, never a guess: which entity becomes which state field, and which
catalog command calls which service. An appliance with nothing mapped simply does not appear — that
is better than an entity that exists and cannot be driven.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from adapters.base.models import DeviceCapability
from core.connectors.base import ConnectorBase, ConnectorKind
from core.connectors.registry import register_connector
from core.device_catalog import CommandOutcome, get_catalog
from core.safety import SafetyRule, get_safety_gate

if TYPE_CHECKING:
    from collections.abc import Iterable

logger = logging.getLogger(__name__)


@dataclass
class HomeAssistantCommandSpec:
    """One catalog command, translated into a Home Assistant service call."""

    domain: str
    service: str
    entity_id: str
    value_field: str | None = None


@dataclass
class HomeAssistantDeviceSpec:
    """An appliance in Home Assistant, described by what it must become here."""

    device_id: str
    name: str
    entities: dict[str, str] = field(default_factory=dict)  # stato del catalog -> entity_id
    attributes: dict[str, str] = field(default_factory=dict)  # stato del catalog -> attributo HA
    commands: dict[str, HomeAssistantCommandSpec] = field(default_factory=dict)
    capabilities: list[str] = field(default_factory=list)
    model: str = ""
    vendor: str = ""
    poll_interval: int = 30


@dataclass
class HomeAssistantImportSpec:
    """Where Home Assistant is, and which appliances to take from it."""

    base_url: str
    token: str
    devices: list[HomeAssistantDeviceSpec] = field(default_factory=list)
    timeout: float = 10.0
    quiet_hours: str | None = None
    inhibit_topic: str | None = None


class HomeAssistantConnector(ConnectorBase):
    """Reads entities from Home Assistant and drives them through services."""

    kind = ConnectorKind.BORROWED

    def __init__(self, spec: HomeAssistantImportSpec, client_factory: Any = None) -> None:
        super().__init__("homeassistant")
        self._spec = spec
        self._client_factory = client_factory
        self._next_poll: dict[str, float] = {}

    # ── lifecycle ────────────────────────────────────────────────────────────────────────

    def _run(self) -> None:
        if not self._spec.devices:
            logger.info("Home Assistant import: nothing configured")
            return
        self._register_all()
        for device in self._spec.devices:
            self._refresh(device)
        while not self._stop.wait(1.0):
            now = time.time()
            for device in self._spec.devices:
                if now < self._next_poll.get(device.device_id, 0.0):
                    continue
                self._next_poll[device.device_id] = now + device.poll_interval
                self._refresh(device)

    def _register_all(self) -> None:
        catalog = get_catalog()
        rule = self._safety_rule()
        for device in self._spec.devices:
            catalog.upsert(
                device.device_id,
                name=device.name,
                model=device.model,
                vendor=device.vendor,
                protocol="homeassistant",
                capabilities=[_capability(item) for item in device.capabilities],
                command_handler=lambda command, value, _id=device.device_id: self._command(
                    _id, command, value
                ),
            )
            if rule is not None:
                get_safety_gate().register(device.device_id, rule)
            self._record(device.device_id)

    def _safety_rule(self) -> SafetyRule | None:
        """The one rule every imported device shares, or nothing when none was configured.

        A rule with neither a window nor an inhibit topic would never refuse anything, so it is
        not registered at all: an empty guard is worse than no guard, because the preflight would
        then report a device as protected when it is not.
        """
        if not self._spec.quiet_hours and not self._spec.inhibit_topic:
            return None
        return SafetyRule(
            name="homeassistant-quiet-hours",
            quiet_hours=self._spec.quiet_hours,
            inhibit_key=self._spec.inhibit_topic,
        )

    # ── state ────────────────────────────────────────────────────────────────────────────

    def _client(self) -> Any:
        if self._client_factory is not None:
            return self._client_factory(self._spec)
        import httpx  # noqa: PLC0415

        return httpx.Client(
            base_url=self._spec.base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {self._spec.token}"},
            timeout=self._spec.timeout,
        )

    def _refresh(self, device: HomeAssistantDeviceSpec) -> None:
        wanted = list(device.entities.values())
        if not wanted:
            return
        try:
            with self._client() as client:
                values: dict[str, Any] = {}
                attributes: dict[str, Any] = {}
                for field_name, entity_id in device.entities.items():
                    response = client.get(f"/api/states/{entity_id}")
                    if response.status_code != 200:  # noqa: PLR2004
                        logger.debug(
                            "Home Assistant import: %s answered %s", entity_id, response.status_code
                        )
                        continue
                    payload = response.json()
                    values[field_name] = _coerce(payload.get("state"))
                    attributes[field_name] = payload.get("attributes") or {}
                for field_name, attribute in device.attributes.items():
                    for source_field, source_attributes in attributes.items():
                        if attribute in source_attributes and field_name not in values:
                            values[field_name] = source_attributes[attribute]
                            break
        except Exception as exc:  # noqa: BLE001 - HA irraggiungibile non è un crash
            self._last_error = str(exc)
            get_catalog().set_available(device.device_id, False)
            logger.debug("Home Assistant import: %s unreachable: %s", self._spec.base_url, exc)
            return
        if values:
            get_catalog().update_state(device.device_id, **values)

    # ── commands ─────────────────────────────────────────────────────────────────────────

    def _command(self, device_id: str, command: str, value: Any) -> tuple[CommandOutcome, str]:
        device = next((item for item in self._spec.devices if item.device_id == device_id), None)
        if device is None:
            return CommandOutcome.UNKNOWN_DEVICE, "unknown device"
        spec = device.commands.get(command)
        if spec is None:
            return CommandOutcome.NOT_SUPPORTED, f"{command} is not mapped for this appliance"
        body: dict[str, Any] = {"entity_id": spec.entity_id}
        if spec.value_field is not None:
            if value is None:
                return CommandOutcome.NOT_SUPPORTED, f"{command} needs a value"
            body[spec.value_field] = value
        try:
            with self._client() as client:
                response = client.post(f"/api/services/{spec.domain}/{spec.service}", json=body)
        except Exception as exc:  # noqa: BLE001
            return CommandOutcome.ERROR, str(exc)
        if response.status_code >= 400:  # noqa: PLR2004
            return CommandOutcome.REFUSED, f"Home Assistant answered {response.status_code}"
        return CommandOutcome.OK, "sent"


def _capability(name: str) -> DeviceCapability | None:
    """Capabilities come from configuration text; an unknown one is dropped, not invented."""
    try:
        return DeviceCapability(name)
    except ValueError:
        logger.debug("Home Assistant import: unknown capability %r ignored", name)
        return None


def _coerce(state: Any) -> Any:
    """Home Assistant states are strings, including 'unavailable'."""
    if isinstance(state, str):
        if state in {"unavailable", "unknown", ""}:
            return None
        try:
            return float(state) if "." in state else int(state)
        except ValueError:
            return state
    return state


def specs_from_config(entries: Iterable[dict[str, Any]]) -> list[HomeAssistantImportSpec]:
    """Build specs from configuration, keeping unknown keys out of the way."""
    result: list[HomeAssistantImportSpec] = []
    for entry in entries:
        devices: list[HomeAssistantDeviceSpec] = []
        for raw in entry.get("devices") or []:
            commands = {
                name: HomeAssistantCommandSpec(**payload)
                for name, payload in (raw.get("commands") or {}).items()
            }
            devices.append(
                HomeAssistantDeviceSpec(
                    device_id=str(raw["device_id"]),
                    name=raw.get("name") or str(raw["device_id"]),
                    entities=dict(raw.get("entities") or {}),
                    attributes=dict(raw.get("attributes") or {}),
                    commands=commands,
                    capabilities=list(raw.get("capabilities") or []),
                    model=raw.get("model") or "",
                    vendor=raw.get("vendor") or "",
                    poll_interval=int(raw.get("poll_interval") or 30),
                )
            )
        result.append(
            HomeAssistantImportSpec(
                base_url=str(entry["base_url"]),
                token=str(entry.get("token") or ""),
                devices=devices,
                quiet_hours=entry.get("quiet_hours") or None,
                inhibit_topic=entry.get("inhibit_topic") or None,
            )
        )
    return result


class HomeAssistantImportDeviceConfig(BaseModel):
    """An appliance Home Assistant already knows, described by what it must become here.

    ``entities`` maps a catalog state field to a Home Assistant entity; ``commands`` maps a catalog
    command to a service call. Nothing is inferred: what is not written does not exist.
    """

    device_id: str
    name: str = ""
    model: str = ""
    vendor: str = ""
    poll_interval: int = 30
    capabilities: list[str] = Field(default_factory=list)
    entities: dict[str, str] = Field(default_factory=dict)
    attributes: dict[str, str] = Field(default_factory=dict)
    commands: dict[str, dict[str, str]] = Field(default_factory=dict)


class HomeAssistantImportConfig(BaseModel):
    """Borrow what an existing integration already knows (Haier, Hisense, anything)."""

    base_url: str
    token: str = ""
    # Quiet hours for every device taken from this Home Assistant, as ``HH:MM-HH:MM``. A window
    # that wraps midnight (``22:00-07:00``) is the normal case, not the exception. Stop and pause
    # are never held: a house that cannot be told to stop is not a safe house.
    quiet_hours: str | None = None
    # An MQTT topic whose payload, read at the moment a delayed command would run, decides
    # whether it still should. Judging at the start and not at the request is the whole point:
    # a command queued at 21:59 must not fire at 22:01 because it was accepted at 21:59.
    inhibit_topic: str | None = None
    devices: list[HomeAssistantImportDeviceConfig] = Field(default_factory=list)


@register_connector("homeassistant")
def _from_config(section: Any) -> list[HomeAssistantConnector]:
    """Build one connector per configured Home Assistant; ``section`` is the list of entries."""
    from core.config import MissingSecretError, resolve_env_reference  # noqa: PLC0415

    entries = section if isinstance(section, list | tuple) else [section] if section else []
    built: list[HomeAssistantConnector] = []
    for raw in entries:
        payload = HomeAssistantImportConfig.model_validate(raw).model_dump()
        try:
            payload["token"] = resolve_env_reference(payload.get("token") or "")
        except MissingSecretError as exc:
            logger.warning("Home Assistant import: %s", exc)
            continue
        for spec in specs_from_config([payload]):
            if spec.devices:
                built.append(HomeAssistantConnector(spec))
    return built
