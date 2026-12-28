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


def _homeassistant_config() -> Any:
    """The live ``homeassistant`` section, read from the server's config manager.

    ``core.server`` has no module-level ``config``: the config lives on
    ``server.config_manager.config`` and is swapped when the file is reloaded.
    Reading a missing attribute here used to turn "broker configured" into a 409.
    """
    from core import server  # noqa: PLC0415 - lazy, come per gli altri router

    config_manager = getattr(server, "config_manager", None)
    config = getattr(config_manager, "config", None)
    return getattr(config, "homeassistant", None)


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
    from core.mqtt_discovery import (  # noqa: PLC0415
        DEFAULT_DISCOVERY_PREFIX,
        DEFAULT_NODE_ID,
        DiscoveryConfig,
        MqttDiscoveryPublisher,
    )

    section = _homeassistant_config()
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
            discovery_prefix=getattr(section, "discovery_prefix", None) or DEFAULT_DISCOVERY_PREFIX,
            node_id=getattr(section, "node_id", None) or DEFAULT_NODE_ID,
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


@router.get("/api/ha/preflight")
async def run_preflight(only: str | None = None) -> JSONResponse:
    """Cosa e' rotto adesso, detto in un posto solo e senza segreti.

    ``?only=mqtt,certs`` limita i gruppi: un gruppo rotto non deve impedire di leggerne un altro.
    """
    from core import preflight, server  # noqa: PLC0415 - lazy, come per gli altri router

    selected = [name.strip().lower() for name in only.split(",") if name.strip()] if only else None
    valid_groups = list(preflight.GROUPS)
    unknown = sorted(set(selected or []) - set(valid_groups))
    if unknown:
        # I nomi vengono da chi chiama: si rimandano indietro come dati, insieme all'elenco dei
        # gruppi veri, e mai come testo di un'eccezione (CodeQL py/stack-trace-exposure).
        return JSONResponse(
            {
                "error": "unknown preflight group(s)",
                "unknown": unknown,
                "valid_groups": valid_groups,
            },
            status_code=400,
        )
    config = server.config_manager.config
    try:
        report = await asyncio.to_thread(
            preflight.run,
            catalog=_catalog(),
            connectors=getattr(server, "connectors", []),
            ha_config=config.homeassistant,
            cloud_config=config.cloud_api,
            cert_manager=getattr(server, "cert_manager", None),
            only=selected,
        )
    except ValueError:
        # Rete di sicurezza: la whitelist e' gia' stata fatta sopra, quindi qui si arriva solo per
        # un difetto nostro, e il suo testo resta nel log.
        logger.exception("Il preflight ha rifiutato la richiesta")
        return JSONResponse({"error": "invalid preflight request"}, status_code=400)
    return JSONResponse(report.to_dict())


@router.get("/api/ha/devices/{device_id}/cycles")
async def list_cycles(device_id: str, limit: int = 50) -> JSONResponse:
    """Lo storico dei cicli di un dispositivo, dal piu' vecchio al piu' recente.

    Un dispositivo che non dichiara ``cycle_history`` risponde con una lista vuota, non con un
    errore: "non ne tiene" e' un fatto, non un guasto.
    """
    device = _catalog().get(device_id)
    if device is None:
        return JSONResponse({"error": "unknown device"}, status_code=404)
    return JSONResponse({"device_id": device_id, "cycles": _catalog().cycles(device_id, limit)})


@router.get("/api/ha/profiles")
async def list_profiles() -> JSONResponse:
    """I profili dichiarati, e i file che non si sono potuti leggere.

    Un profilo invalido compare in ``errors`` e non impedisce agli altri di valere: un file
    sbagliato per un dispositivo non deve spegnere gli altri.
    """
    from core.device_profile import load_profiles  # noqa: PLC0415

    profiles, errors = load_profiles()
    return JSONResponse(
        {
            "profiles": [profile.to_dict() for profile in profiles],
            "errors": [{"source": error.source, "reason": error.reason} for error in errors],
            "count": len(profiles),
        }
    )


@router.get("/api/ha/profiles/{profile_id}")
async def get_profile(profile_id: str) -> JSONResponse:
    """Un profilo, con la regola che ne deriva: risponde a "perche' e' stato rifiutato?"."""
    from core.device_profile import load_profiles  # noqa: PLC0415

    profiles, _ = load_profiles()
    for profile in profiles:
        if profile.id == profile_id:
            rule = profile.combined_rule()
            return JSONResponse(
                {
                    "profile": profile.to_dict(),
                    "rule": None
                    if rule is None
                    else {
                        "name": rule.name,
                        "quiet_hours": rule.quiet_hours,
                        "inhibit_key": rule.inhibit_key,
                        "exempt": sorted(rule.exempt),
                        "required_keys": sorted(rule.required_keys),
                        "ranges": {key: list(bounds) for key, bounds in rule.ranges.items()},
                    },
                }
            )
    return JSONResponse({"error": "unknown profile"}, status_code=404)


def _invalid_profile_response(exc: Any) -> JSONResponse:
    """Data, not exception text: which field is wrong and why (CodeQL py/stack-trace-exposure)."""
    return JSONResponse(
        {
            "valid": False,
            "reason": "profile does not validate",
            "errors": [
                {
                    "field": ".".join(str(part) for part in error["loc"]),
                    "message": error["msg"],
                    "type": error["type"],
                }
                for error in exc.errors(include_url=False, include_input=False)
            ],
        },
        status_code=422,
    )


async def _validated_profile(request: Request) -> tuple[Any, JSONResponse | None]:
    """Parse and validate the request body as a profile, or return the error response."""
    from pydantic import ValidationError  # noqa: PLC0415

    from core.device_profile import DeviceProfile  # noqa: PLC0415

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - un corpo illeggibile e' un errore di validazione
        return None, JSONResponse(
            {"valid": False, "reason": "body is not valid JSON"}, status_code=400
        )
    try:
        return DeviceProfile.model_validate(body), None
    except ValidationError as exc:
        return None, _invalid_profile_response(exc)
    except Exception:  # noqa: BLE001 - un difetto nostro non deve diventare un payload
        logger.exception("La validazione di un profilo e' esplosa")
        return None, JSONResponse(
            {"valid": False, "reason": "profile validation failed"}, status_code=500
        )


@router.post("/api/ha/profiles/validate")
async def validate_profile(request: Request) -> JSONResponse:
    """Valida un profilo prima di scriverlo su disco.

    Il corpo e' il profilo stesso. La risposta e' la stessa forma che userebbe il preflight, cosi'
    chi prepara un profilo per un dispositivo nuovo sa *adesso* cosa non va, invece di scoprirlo
    al primo comando rifiutato.
    """
    profile, error = await _validated_profile(request)
    if error is not None:
        return error
    return JSONResponse({"valid": True, "profile": profile.to_dict()})


def _draft_error(
    reason: str, status_code: int, errors: list[dict[str, str]] | None = None
) -> JSONResponse:
    return JSONResponse(
        {"valid": False, "reason": reason, "errors": errors or [], "installed": False},
        status_code=status_code,
    )


def _parse_draft_body(  # noqa: PLR0911
    body: Any,
) -> tuple[dict[str, Any], dict[str, Any], list[Any], bool, str | None] | JSONResponse:
    """Extract and shape-check the draft request fields (CodeQL: never echo input back)."""
    meta = body.get("meta", {})
    mapping = body.get("mapping", {})
    samples = body.get("samples", [])
    if not isinstance(meta, dict):
        return _draft_error("meta must be an object", 400)
    if not isinstance(mapping, dict):
        return _draft_error("mapping must be an object", 400)
    if not isinstance(samples, list):
        return _draft_error("samples must be a list", 400)
    if any(not isinstance(sample, dict) for sample in samples):
        return _draft_error("every sample must be an object", 400)
    use_llm = body.get("use_llm", False)
    if not isinstance(use_llm, bool):
        return _draft_error("use_llm must be a boolean", 400)
    profile = body.get("profile")
    if profile is not None and not isinstance(profile, str):
        return _draft_error("profile must be a string", 400)
    return meta, mapping, samples, use_llm, profile.strip() if profile else None


async def _llm_draft_fields(
    meta: dict[str, Any],
    mapping: dict[str, Any],
    samples: list[Any],
    preferred: str | None,
) -> tuple[dict[str, Any] | None, str | None, JSONResponse | None]:
    """Ask the configured LLM for draft fields; raw provider errors stay in the log."""
    from core import server  # noqa: PLC0415
    from core.llm.parser import _parse_llm_json  # noqa: PLC0415
    from core.llm.prompts import build_profile_draft_prompt  # noqa: PLC0415

    service = getattr(server, "llm_decipher_service", None)
    if not service:
        return None, None, _draft_error("Service not ready", 503)
    if not service.is_enabled():
        return None, None, _draft_error("LLM deciphering is disabled", 409)
    if not service.available_profiles(preferred):
        return None, None, _draft_error("no enabled LLM profile", 409)
    prompt = build_profile_draft_prompt(meta, mapping, samples, observed=None)
    result = await service.call_profile_chain(prompt=prompt, preferred=preferred)
    if not result.get("success"):
        logger.warning("LLM profile draft failed: %s", result.get("error", ""))
        return None, None, _draft_error("LLM draft failed", 502)
    llm_fields = _parse_llm_json(result.get("content", ""))
    if llm_fields is None:
        logger.warning("LLM profile draft was not a JSON object")
        return None, None, _draft_error("LLM returned an unparseable draft", 502)
    used_profile = result.get("profile")
    return llm_fields, used_profile if isinstance(used_profile, str) else None, None


@router.post("/api/ha/profiles/draft")
async def draft_profile_route(request: Request) -> JSONResponse:
    """Progetta un profilo candidato dal traffico osservato, senza scrivere niente su disco.

    Le regole deterministiche leggono gli stessi payload che capisce il connettore
    JSON-over-MQTT; con ``use_llm: true`` un LLM propone i campi che le regole non hanno
    saputo dedurre. Il risultato e' una proposta da rivedere: l'installazione resta
    l'atto esplicito ``POST /api/ha/profiles``, e nessun percorso di draft scrive file,
    registra dispositivi o pubblica discovery.
    """
    from core.profile_draft import draft_profile  # noqa: PLC0415

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - un corpo illeggibile e' un errore del chiamante
        return _draft_error("body is not valid JSON", 400)
    if not isinstance(body, dict):
        return _draft_error("body must be a JSON object", 400)
    parsed = _parse_draft_body(body)
    if isinstance(parsed, JSONResponse):
        return parsed
    meta, mapping, samples, use_llm, preferred = parsed

    llm_fields: dict[str, Any] | None = None
    llm_profile: str | None = None
    if use_llm:
        llm_fields, llm_profile, error = await _llm_draft_fields(meta, mapping, samples, preferred)
        if error is not None:
            return error

    result = draft_profile(
        meta=meta,
        mapping=mapping,
        samples=samples,
        llm_fields=llm_fields,
        llm_profile=llm_profile,
    )
    if result["valid"]:
        return JSONResponse(result)
    return JSONResponse({**result, "reason": "draft does not validate"}, status_code=422)


@router.post("/api/ha/profiles")
async def install_profile(request: Request) -> JSONResponse:
    """Installa un profilo gia' validato e rivisto nel direttorio locale dei profili.

    Il corpo e' il profilo stesso: non si scarica niente da un indirizzo indicato dal corpo, e
    l'installazione e' sempre un atto esplicito di chi chiama. Un profilo invalido non scrive
    nulla; uno con lo stesso ``id`` di un profilo gia' installato lo sostituisce.
    """
    from core.device_profile import install_profile as write_profile  # noqa: PLC0415

    profile, error = await _validated_profile(request)
    if error is not None:
        return error
    try:
        result = write_profile(profile)
    except ValueError:
        return JSONResponse(
            {
                "installed": False,
                "reason": "profile id is not installable as a file name",
                "id": profile.id,
            },
            status_code=422,
        )
    except OSError:
        logger.exception("L'installazione del profilo %s e' fallita", profile.id)
        return JSONResponse(
            {"installed": False, "reason": "profile could not be written"}, status_code=500
        )
    return JSONResponse({"installed": True, **result})


@router.post("/api/ha/profiles/{profile_id}/onboard")
async def onboard_profile_route(profile_id: str, request: Request) -> JSONResponse:
    """Trasforma un profilo gia' caricato in un dispositivo usabile, senza rami per produttore.

    Il catalogo registra il dispositivo e la regola di sicurezza dichiarata dal profilo, il
    modello delle entita' deduce le entita' Home Assistant dalle capability, e i payload di
    discovery MQTT nascono da quelle entita'. Tutto questo e' locale e non tocca la rete.

    Con ``?publish=true`` i payload vengono anche pubblicati sul broker configurato in
    ``homeassistant``; senza un broker la risposta e' 409 invece di inventare un indirizzo.
    Un handler gia' presente sul dispositivo nel catalogo viene conservato.
    """
    from core.device_profile import load_profiles  # noqa: PLC0415
    from core.mqtt_discovery import (  # noqa: PLC0415
        DEFAULT_DISCOVERY_PREFIX,
        DEFAULT_NODE_ID,
        DiscoveryConfig,
        MqttDiscoveryPublisher,
    )
    from core.onboarding import DiscoveryPublishError  # noqa: PLC0415
    from core.onboarding import onboard_profile as run_onboarding  # noqa: PLC0415

    profiles, _errors = load_profiles()
    profile = next((item for item in profiles if item.id == profile_id), None)
    if profile is None:
        return JSONResponse({"error": "unknown profile", "profile_id": profile_id}, status_code=404)

    query = request.query_params
    publish = str(query.get("publish", "")).lower() in {"1", "true", "yes"}
    firmware_version = query.get("firmware_version") or None
    section = _homeassistant_config()
    discovery_prefix = getattr(section, "discovery_prefix", None) or DEFAULT_DISCOVERY_PREFIX
    node_id = getattr(section, "node_id", None) or DEFAULT_NODE_ID

    publisher: Any = None
    try:
        if publish:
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
                    discovery_prefix=discovery_prefix,
                    node_id=node_id,
                )
            )
        result = run_onboarding(
            profile,
            discovery_prefix=discovery_prefix,
            node_id=node_id,
            firmware_version=firmware_version,
            publisher=publisher,
        )
    except DiscoveryPublishError:
        # Il testo dell'eccezione (host, porta o credenziali del broker) resta nel log del modulo.
        return JSONResponse(
            {"success": False, "error": "MQTT discovery publish failed"}, status_code=502
        )
    except Exception:  # noqa: BLE001 - un difetto nostro non deve diventare un payload
        logger.exception("L'onboarding del profilo %s e' esploso", profile.id)
        return JSONResponse({"onboarded": False, "reason": "onboarding failed"}, status_code=500)
    finally:
        if publisher is not None:
            publisher.close()
    return JSONResponse(result)


@router.post("/api/ha/devices/{device_id}/command")
async def send_command(device_id: str, request: Request) -> JSONResponse:
    """Send one command to a device through its adapter's handler.

    ``{"command": "start"}`` or ``{"command": "set_target_temperature", "value": 40}``.

    An optional ``request_id`` makes the call idempotent for a short window: a sender that
    retries the same id gets the answer it already got instead of applying the change twice.
    Without an id nothing is remembered, because there is nothing to recognise a retry by.

    ``defer_until`` (ISO 8601) declares the moment the command will actually run. The quiet
    hours and the inhibit flag are judged at *that* moment, not now: a job scheduled for 07:00
    must not be accepted at 23:00 and then run at 23:00.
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
    from datetime import datetime  # noqa: PLC0415

    from core.dedup import get_dedup_cache  # noqa: PLC0415
    from core.device_catalog import CommandOutcome  # noqa: PLC0415

    defer_until: datetime | None = None
    raw_defer = body.get("defer_until")
    if raw_defer:
        try:
            defer_until = datetime.fromisoformat(str(raw_defer))
        except ValueError:
            return JSONResponse(
                {"success": False, "error": "defer_until must be ISO 8601"}, status_code=400
            )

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

    outcome, message = _catalog().command(
        device_id, str(command), body.get("value"), defer_until=defer_until
    )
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
