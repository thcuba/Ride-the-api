"""What a consumer reads instead of learning a protocol.

Home Assistant (or a webhook, or anything later) should not know whether a device speaks
JSON-over-MQTT, Modbus or a vendor cloud. It asks this API what devices exist, what each can do,
and what it last reported — then decides how to present them.

Deliberately read-mostly and vendor-free: the only write is a command, and it goes through
whatever handler the device's adapter installed. A device with no handler says so instead of
pretending the command was sent.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from core.entity_model import (
    SUPPORTED_PLATFORMS,
    entities_for_catalog_device,
    entities_to_dicts,
)

logger = logging.getLogger(__name__)


def _catalog() -> Any:
    """Import lazily: importing the catalog at module level drags the adapters in and breaks
    the initialisation order of ``core.routes`` (circular import on ``resilience``)."""
    from core.device_catalog import get_catalog  # noqa: PLC0415

    return get_catalog()


router = APIRouter(tags=["homeassistant"])


@router.get("/api/ha/devices")
async def list_devices() -> JSONResponse:
    """Every known device, with capabilities, last known state and the entities it implies.

    ``entities`` is here rather than only on the per-device route because a consumer polls this
    one: making it ask again per device would be one round trip per device per cycle.
    """
    catalog = _catalog()
    devices = catalog.snapshot()
    for device in devices:
        device["entities"] = entities_to_dicts(entities_for_catalog_device(device))
    return JSONResponse({"devices": devices, "count": len(devices)})


@router.get("/api/ha/devices/{device_id}")
async def get_device(device_id: str) -> JSONResponse:
    device = _catalog().get(device_id)
    if device is None:
        return JSONResponse({"error": "unknown device", "device_id": device_id}, status_code=404)
    payload = device.to_dict(include_handler=True)
    payload["entities"] = entities_to_dicts(entities_for_catalog_device(payload))
    return JSONResponse(payload)


@router.get("/api/ha/devices/{device_id}/entities")
async def get_device_entities(device_id: str) -> JSONResponse:
    """Le entita' che questo dispositivo merita, dedotte dalle capability che dichiara.

    Un consumatore non deve sapere che cosa sia il prodotto: chiede qui e riceve una lista di
    descrittori, ognuno con la piattaforma e i comandi che il hub accetta.
    """
    device = _catalog().get(device_id)
    if device is None:
        return JSONResponse({"error": "unknown device", "device_id": device_id}, status_code=404)
    entities = entities_for_catalog_device(device.to_dict())
    return JSONResponse(
        {"device_id": device_id, "entities": entities_to_dicts(entities), "count": len(entities)}
    )


@router.get("/api/ha/mqtt/discovery")
async def mqtt_discovery_payloads() -> JSONResponse:
    """I payload di discovery MQTT per tutto il catalogo, senza pubblicare nulla.

    Serve a chi ha gia' un broker ma vuole vedere che cosa il hub direbbe prima di dirlo, e a
    chi pubblica con i propri strumenti invece di lasciar fare a noi.
    """
    from core.mqtt_discovery import build_all_payloads  # noqa: PLC0415

    published: list[dict[str, Any]] = []
    for device in _catalog().snapshot():
        entities = entities_for_catalog_device(device)
        for topic, payload in build_all_payloads(device, entities):
            published.append({"topic": topic, "payload": payload})
    return JSONResponse({"messages": published, "count": len(published)})


@router.post("/api/ha/mqtt/discovery/publish")
async def mqtt_discovery_publish() -> JSONResponse:
    """Pubblica la discovery sul broker configurato in ``homeassistant``.

    Senza un broker configurato non si inventa un indirizzo: si dice che manca.
    """
    from core import server  # noqa: PLC0415 - lazy, come per gli altri router
    from core.mqtt_discovery import (  # noqa: PLC0415
        DiscoveryConfig,
        MqttDiscoveryPublisher,
    )

    section = getattr(getattr(server, "config", None), "homeassistant", None)
    if section is None or not getattr(section, "host", ""):
        return JSONResponse(
            {"success": False, "error": "no MQTT broker configured under 'homeassistant'"},
            status_code=409,
        )

    publisher = MqttDiscoveryPublisher(
        DiscoveryConfig(
            host=section.host,
            port=int(section.port),
            username=section.username,
            password=section.password,
            discovery_prefix=section.discovery_prefix,
            node_id=section.node_id,
        )
    )
    sent = 0
    try:
        for device in _catalog().snapshot():
            sent += publisher.publish_device(device, entities_for_catalog_device(device))
    except Exception as exc:  # noqa: BLE001 - un broker giu' non e' un crash del hub
        logger.warning("MQTT discovery: pubblicazione fallita: %s", exc)
        # Il messaggio dell'eccezione (che puo' contenere host, porta o credenziali del broker)
        # e' gia' nel log: al chiamante una categoria, non il testo grezzo.
        return JSONResponse(
            {"success": False, "error": "MQTT discovery publish failed", "published": sent},
            status_code=502,
        )
    finally:
        publisher.close()
    return JSONResponse({"success": True, "published": sent})


@router.get("/api/ha/capabilities")
async def list_capabilities() -> JSONResponse:
    """Which capabilities are actually in use, so a consumer can plan its entities."""
    used: dict[str, list[str]] = {}
    for device in _catalog().all():
        for capability in device.capabilities:
            used.setdefault(str(capability), []).append(device.device_id)
    return JSONResponse({"capabilities": used, "platforms": list(SUPPORTED_PLATFORMS)})


@router.get("/api/ha/connectors")
async def list_connectors() -> JSONResponse:
    """Chi sta parlando ai dispositivi, e con che esito: senza questo, un connettore morto tace."""
    from core import server  # noqa: PLC0415 - lazy, come per gli altri router
    from core.connectors import report_all  # noqa: PLC0415

    running = getattr(server, "connectors", [])
    return JSONResponse({"connectors": report_all(running), "count": len(running)})


@router.get("/api/ha/discover")
async def discover_devices(subnet: str | None = None) -> JSONResponse:
    """Cosa c'è in rete, senza credenziali: il primo passo per chi non sa cosa configurare.

    Il broadcast non richiede una subnet; lo scan delle porte sì, e viene limitato.
    """
    from core.connectors.discovery import discover  # noqa: PLC0415

    result = await asyncio.to_thread(discover, subnet)
    return JSONResponse(result)


@router.get("/api/ha/events")
async def list_events(limit: int = 20) -> JSONResponse:
    """Gli ultimi fatti puntuali (un ciclo finito, una porta aperta), non lo stato."""
    return JSONResponse({"events": _catalog().recent_events(limit)})


@router.post("/api/ha/devices/{device_id}/command")
async def send_command(device_id: str, request: Request) -> JSONResponse:
    """Send one command to a device through its adapter's handler.

    ``{"command": "start"}`` or ``{"command": "set_target_temperature", "value": 40}``.

    An optional ``request_id`` makes the call idempotent for a short window: a sender that
    retries the same id gets the answer it already got instead of applying the change twice.
    Without an id nothing is remembered, because there is nothing to recognise a retry by.
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - a malformed body is not a reason to crash
        body = {}
    if not isinstance(body, dict):
        body = {}
    command = body.get("command")
    if not command:
        return JSONResponse({"success": False, "error": "no command"}, status_code=400)
    from core.dedup import get_dedup_cache  # noqa: PLC0415
    from core.device_catalog import CommandOutcome  # noqa: PLC0415

    request_id = body.get("request_id")
    if request_id is None or str(request_id) == "":
        request_id = None
    cache = get_dedup_cache()
    if request_id is not None:
        cached = cache.get(device_id, request_id)
        if cached is not None:
            payload, cached_status = cached
            logger.info("API: request %r su %s era un duplicato", request_id, device_id)
            return JSONResponse({**payload, "duplicate": True}, status_code=cached_status)

    outcome, message = _catalog().command(device_id, str(command), body.get("value"))
    ok = outcome is CommandOutcome.OK
    logger.info("API: comando %r su %s -> %s", command, device_id, outcome)
    status = 200 if ok else (404 if outcome is CommandOutcome.UNKNOWN_DEVICE else 409)
    payload = {
        "success": ok,
        "outcome": str(outcome),
        "message": message,
        "device_id": device_id,
    }
    if request_id is not None:
        cache.put(device_id, request_id, (payload, status))
    return JSONResponse(payload, status_code=status)
