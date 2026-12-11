"""
Home Assistant MQTT discovery publisher.

Publishes the entity descriptors produced by ``core.entity_model`` as Home
Assistant MQTT discovery payloads, so an HA instance with the MQTT integration
can pick up every device the hub knows about without a custom component.

The discovery topic layout and the retained-publish convention are derived from
``JustAnotherPU/mova-local-ha`` (``mova_local/discovery.py``); the transport here
uses ``paho-mqtt`` (already a project dependency) instead of a hand-rolled
codec. See THIRD_PARTY_NOTICES.md.

Original work: Copyright (c) JustAnotherPU -- MIT License.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from core.entity_model import EntityDescriptor

logger = logging.getLogger(__name__)

DEFAULT_DISCOVERY_PREFIX = "homeassistant"
DEFAULT_NODE_ID = "ride_the_api"


@dataclass
class DiscoveryConfig:
    """Where and how to publish discovery payloads."""

    host: str = "localhost"
    port: int = 1883
    username: str | None = None
    password: str | None = None
    discovery_prefix: str = DEFAULT_DISCOVERY_PREFIX
    node_id: str = DEFAULT_NODE_ID
    retain: bool = True
    qos: int = 0
    client_id: str = "ride-the-api-discovery"


def _slug(value: str) -> str:
    """HA object ids must be lowercase alphanumeric/underscore."""
    out = []
    for ch in value.lower():
        out.append(ch if ch.isalnum() else "_")
    slug = "".join(out).strip("_")
    while "__" in slug:
        slug = slug.replace("__", "_")
    return slug or "entity"


def _device_block(device: dict[str, Any]) -> dict[str, Any]:
    """The shared ``device`` block that groups entities under one HA device."""
    block: dict[str, Any] = {
        "identifiers": [f"ride_the_api_{device['device_id']}"],
        "name": device.get("name") or device["device_id"],
        "manufacturer": device.get("vendor") or "Ride-the-API",
        # ``to_dict()`` emette ``protocol``, non ``device_type``: leggere la chiave sbagliata
        # faceva finire ogni dispositivo in Home Assistant come modello "unknown".
        "model": device.get("model") or device.get("protocol") or "unknown",
        "via_device": DEFAULT_NODE_ID,
    }
    if device.get("firmware_version"):
        block["sw_version"] = device["firmware_version"]
    return block


def build_discovery_payload(
    device: dict[str, Any],
    entity: EntityDescriptor,
    *,
    discovery_prefix: str = DEFAULT_DISCOVERY_PREFIX,
    node_id: str = DEFAULT_NODE_ID,
) -> tuple[str, dict[str, Any]]:
    """Build ``(topic, payload)`` for one entity.

    ``device`` is the dict returned by ``GET /api/devices/{id}``.

    Il payload contiene solo chiavi che Home Assistant riconosce: ``platform`` e' il segmento del
    topic, non un campo, e ``command_map`` non esiste nel protocollo di discovery. La discovery e'
    quindi di sola lettura: un ``command_topic`` verso un topic che nessuno ascolta darebbe
    entita' che sembrano comandabili e non lo sono. I comandi passano dall'integrazione HACS o da
    ``POST /api/ha/devices/{id}/command``.
    """
    object_id = _slug(entity.entity_id)
    topic = f"{discovery_prefix}/{entity.platform}/{node_id}/{object_id}/config"

    payload: dict[str, Any] = {
        "unique_id": f"ride_the_api_{object_id}",
        "name": entity.name,
        "device": _device_block(device),
    }
    if entity.device_class:
        payload["device_class"] = entity.device_class
    if entity.unit:
        payload["unit_of_measurement"] = entity.unit
    if not entity.enabled_by_default:
        payload["enabled_by_default"] = False

    if entity.state_attributes:
        payload["json_attributes_topic"] = f"{node_id}/{object_id}/attributes"
    if entity.platform == "event" and entity.state_attributes:
        # Home Assistant rifiuta un'entita' ``event`` senza ``event_types``, e li vuole in
        # cima al payload, non dentro gli attributi. Sono gli stessi valori che l'entita'
        # dichiara: qui si spostano soltanto dove il protocollo di discovery li cerca.
        event_types = entity.state_attributes.get("event_types")
        if event_types:
            payload["event_types"] = list(event_types)

    return topic, payload


def build_all_payloads(
    device: dict[str, Any],
    entities: list[EntityDescriptor],
    *,
    discovery_prefix: str = DEFAULT_DISCOVERY_PREFIX,
    node_id: str = DEFAULT_NODE_ID,
) -> list[tuple[str, dict[str, Any]]]:
    """Build every ``(topic, payload)`` pair for a device."""
    return [
        build_discovery_payload(device, entity, discovery_prefix=discovery_prefix, node_id=node_id)
        for entity in entities
    ]


@dataclass
class MqttDiscoveryPublisher:
    """Publishes discovery payloads to an MQTT broker.

    The client is created lazily so importing this module never opens a socket.
    """

    config: DiscoveryConfig = field(default_factory=DiscoveryConfig)
    _client: Any = None

    def _ensure_client(self) -> Any:  # noqa: ANN401 - paho's Client, imported lazily
        if self._client is not None:
            return self._client
        try:
            import paho.mqtt.client as mqtt  # noqa: PLC0415 - solo chi pubblica paga il costo
        except ImportError as exc:  # pragma: no cover - dependency is declared
            raise RuntimeError("paho-mqtt is required for MQTT discovery") from exc

        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=self.config.client_id,
        )
        if self.config.username:
            client.username_pw_set(self.config.username, self.config.password)
        client.connect(self.config.host, self.config.port, keepalive=60)
        client.loop_start()
        self._client = client
        return client

    def publish_device(self, device: dict[str, Any], entities: list[EntityDescriptor]) -> int:
        """Publish all entities of one device. Returns the number of payloads sent."""
        client = self._ensure_client()
        pairs = build_all_payloads(
            device,
            entities,
            discovery_prefix=self.config.discovery_prefix,
            node_id=self.config.node_id,
        )
        for topic, payload in pairs:
            client.publish(
                topic,
                json.dumps(payload, separators=(",", ":")),
                qos=self.config.qos,
                retain=self.config.retain,
            )
        logger.info(f"Published {len(pairs)} discovery payloads for {device['device_id']}")
        return len(pairs)

    def remove_device(self, device_id: str, entities: list[EntityDescriptor]) -> int:
        """Clear retained discovery payloads for a device."""
        client = self._ensure_client()
        removed = 0
        for entity in entities:
            object_id = _slug(entity.entity_id)
            topic = (
                f"{self.config.discovery_prefix}/{entity.platform}/"
                f"{self.config.node_id}/{object_id}/config"
            )
            client.publish(topic, "", qos=self.config.qos, retain=True)
            removed += 1
        logger.info("Cleared %d discovery payloads for %s", removed, device_id)
        return removed

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.loop_stop()
                self._client.disconnect()
            except Exception as e:  # pragma: no cover - best effort
                logger.debug(f"MQTT disconnect failed: {e}")
            self._client = None
