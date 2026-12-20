"""

Local Cloud Replacement Proxy - Main entry point.

Intercepts device traffic, learns protocol via LLM, serves responses locally.

"""

from __future__ import annotations

import asyncio  # noqa: TC003
import contextlib
import json
import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from adapters import get_registered_registry
from adapters.base import (
    InterceptedRequest,
    ProtocolAdapterRegistry,
    ProtocolType,
)
from core.buffer import (
    create_buffer_store,
    dispose_memory_db,
    get_buffer_backend,
    initialize_buffer_backend,
)
from core.cert_manager import CertManager, get_cert_manager
from core.cloud_api import CloudApiDevice, CloudApiSettings, start_cloud_api
from core.config import (
    get_config_manager,
)
from core.connection_watchdog import ConnectionWatchdog
from core.database import (
    DatabaseManager,
    RelayedConnection,
    init_db_manager,
)
from core.device_catalog import configure_catalog
from core.dns_discovery import DNSDiscoveryRecorder, get_dns_recorder, set_dns_recorder
from core.dns_server import get_dns_interceptor
from core.homeassistant_bridge import DeviceSpec, HomeAssistantBridge, HomeAssistantSettings
from core.llm_decipher import LLMDecipherService, get_llm_decipher
from core.logging_config import get_log_level, setup_logging
from core.modification import get_modification_engine
from core.observability import (
    MetricsRegistry,
    MetricsServer,
    build_tracer,
    get_tracer,
)
from core.observability import (
    registry as metrics_registry,
)
from core.paths import resource_path
from core.pipeline import (
    LearningOrchestrator,
    get_orchestrator,
)
from core.protocol_servers import (
    discover_server_plugin_entry_points,
    get_protocol_server_manager,
    register_standard_plugins,
)
from core.proxy import (
    _BODYLESS_STATUSES,
    _DEVICE_ID_HEADERS,
    _ENRICHMENT_FIELDS,
    _LAST_SEEN_WRITE_INTERVAL_S,
    _MAX_CLAIMED_DEVICE_ID,
    _MAX_MODIFICATION_DELAY_S,
    _RESPONSE_HOP_BY_HOP,
    _apply_response_modifications,
    _discard_pending_capture,
    _extract_device_id,
    _forward_bypassed_request,
    _get_request_body,
    _is_local_ip,
    _last_seen_is_stale,
    _local_http_response,
    _modification_delay,
    _raw_target,
    _resolve_device_for_ip,
    _select_handler_adapter,
    _upstream_response,
    handle_device_seen,
    handle_protocol_failure,
    handle_protocol_request,
    handle_protocol_response,
    handle_tls_decrypted_request,
    handle_tls_upstream_failure,
    handle_tls_upstream_response,
    mark_device_untrusted,
    proxy_router,
    proxy_vendor_request,
    record_relayed_connection,
    resolve_upstream,
    should_relay_tls,
)
from core.resilience import AutoSwitchScheduler
from core.routes import (
    devices_router,
    dns_router,
    homeassistant_router,
    llm_router,
    patterns_router,
    protocols_router,
    sniffer_router,
    system_router,
    tls_router,
    webui_router,
)
from core.routes.dns import _apply_dns_settings
from core.routes.resilience import register_resilience_routes
from core.security import (
    ControlPlaneAuthMiddleware,
    CrossSiteRequestGuard,
    MaxBodySizeMiddleware,
    SecurityHeadersMiddleware,
    WebUiRevalidateMiddleware,
    setup_token,
)
from core.tls_frontend import TLSFrontend, start_tls_frontend
from core.tls_mitm import (
    TLSMITMServer,
    get_tls_mitm_server,
)
from core.traffic_selector import get_traffic_selector
from core.upstream_resolver import (
    _apply_config,
    is_self_address,
    is_self_device,
    self_addresses,
    self_connection_reason,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from types import ModuleType

    from core.config import Config

__all__ = [
    # Re-exported from core.proxy for backward compatibility
    "_BODYLESS_STATUSES",
    "_DEVICE_ID_HEADERS",
    "_ENRICHMENT_FIELDS",
    "_LAST_SEEN_WRITE_INTERVAL_S",
    "_MAX_CLAIMED_DEVICE_ID",
    "_MAX_MODIFICATION_DELAY_S",
    "_RESPONSE_HOP_BY_HOP",
    "_apply_response_modifications",
    "_discard_pending_capture",
    "_extract_device_id",
    "_forward_bypassed_request",
    "_get_request_body",
    "_is_local_ip",
    "_last_seen_is_stale",
    "_local_http_response",
    "_modification_delay",
    "_raw_target",
    "_resolve_device_for_ip",
    "_select_handler_adapter",
    "_upstream_response",
    "handle_device_seen",
    "handle_protocol_failure",
    "handle_protocol_request",
    "handle_protocol_response",
    "handle_tls_decrypted_request",
    "handle_tls_upstream_failure",
    "handle_tls_upstream_response",
    "is_self_address",
    "is_self_device",
    "mark_device_untrusted",
    "proxy_router",
    "proxy_vendor_request",
    "record_relayed_connection",
    "resolve_upstream",
    "self_addresses",
    "self_connection_reason",
    "should_relay_tls",
    # Re-exported types and getters for backward compatibility
    "InterceptedRequest",
    "ProtocolType",
    "RelayedConnection",
    "get_modification_engine",
    "get_tracer",
    "get_traffic_selector",
    # Application & lifecycle symbols
    "APP_VERSION_FALLBACK",
    "_UPDATER_STRIP_ENV",
    "adapter_registry",
    "app",
    "auto_switch_scheduler",
    "config_manager",
    "connection_watchdog",
    "db_manager",
    "llm_decipher_service",
    "main",
    "metrics_server",
    "orchestrator",
    "refresh_runtime_gauges",
    "runtime_version",
    "tls_mitm_server",
    "updater_env",
]

# Path to webui directory (bundle-aware: works in source and PyInstaller builds)

WEBUI_DIR = resource_path("webui")

DASHBOARD_HTML = WEBUI_DIR / "dashboard.html"

PATTERNS_HTML = WEBUI_DIR / "patterns.html"

CONFIG_HTML = WEBUI_DIR / "config.html"

OPTIONS_HTML = WEBUI_DIR / "options.html"


# Loader-path vars that PyInstaller sets to point at its bundled libssl/libcrypto.

# Spawned curl/git would load the bundle copies and fail at startup ("libssl.so.3:

# version `OPENSSL_3.x' not found"), killing the update download. Always stripped

# from child-process environments.

_UPDATER_STRIP_ENV = ("LD_LIBRARY_PATH", "LD_PRELOAD", "DYLD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES")


def updater_env() -> dict[str, str]:
    """Return the current environment without PyInstaller loader-path variables.



    The update/installer scripts are launched as detached child processes; under a

    frozen bundle the inherited ``LD_LIBRARY_PATH`` (pointing into ``_internal/``)

    shadows the system OpenSSL and breaks ``curl``/``git``. Returns an env safe to

    spawn the updater with (system dynamic libraries are used instead).

    """

    return {k: v for k, v in os.environ.items() if k not in _UPDATER_STRIP_ENV}


# Configure logging

setup_logging(level="INFO", fmt="json")

logger = logging.getLogger(__name__)


# Global instances

db_manager: DatabaseManager | None = None

adapter_registry: ProtocolAdapterRegistry | None = None

orchestrator: LearningOrchestrator | None = None

llm_decipher_service: LLMDecipherService | None = None

config_manager = get_config_manager()

tls_mitm_server: TLSMITMServer | None = None

cert_manager: CertManager | None = None

auto_switch_scheduler: AutoSwitchScheduler | None = None

tls_frontend: TLSFrontend | None = None
homeassistant_bridges: list[HomeAssistantBridge] = []
cloud_api_server: Any = None
cloud_api_task: asyncio.Task[Any] | None = None
connectors: list[Any] = []
connector_capture: Any = None
exchange_tracker: Any = None

metrics_server: MetricsServer | None = None

_metrics_scrape_task: asyncio.Task | None = None

_otel_tracer: object | None = None

connection_watchdog: ConnectionWatchdog | None = None


APP_VERSION_FALLBACK = "0.2.0"


# How often the metrics gauge refreshing worker re-reads live state (seconds).

_METRICS_SCRAPE_INTERVAL = 10


def runtime_version() -> str:
    """Return the installed release/tag version.



    The deploy scripts (``deploy/rideapi``, ``bootstrap.sh``, ``update.sh``)

    write the installed tag to ``<install-dir>/VERSION``; in both the source

    tree and the frozen bundle the process CWD is the install root, so the

    file is read from there. Falls back to the hardcoded app version when the

    file is absent (e.g. a dev checkout without a version stamp).

    """

    try:
        v = Path.cwd() / "VERSION"

        if v.is_file():
            text = v.read_text(encoding="utf-8").strip()

            if text:
                return text

    except OSError:
        pass

    return APP_VERSION_FALLBACK


# Protocol server instances (lazy-loaded on first access)

protocol_servers: dict[str, object] = {}

protocol_server_tasks: dict[str, asyncio.Task] = {}


# Event loop the protocol-server manager is active on; refreshed at every

# startup and used by the config-reload callback (which runs on the config

# watch thread) to schedule async start/stop via run_coroutine_threadsafe.

_protocol_event_loop: asyncio.AbstractEventLoop | None = None


# ── Application Lifespan ───────────────────────────────────────────────────────


async def _init_core_runtime(config: Config) -> None:
    """Initialize persistent databases, buffer backends, orchestrator, and adapters."""
    global db_manager, adapter_registry, orchestrator, llm_decipher_service  # noqa: PLW0603

    if config.security.auth_enabled and not config.security.password:
        setup_token(Path(config.core.device_db_dir).parent / "setup-token")

    data_dir = Path(config.core.device_db_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    # identity and capabilities survive a restart; live state does not (a stale value is worse
    # than no value)
    configure_catalog(data_dir / "device_catalog.json")

    db_manager = init_db_manager(
        core_db_url=config.core.database_url,
        device_db_dir=data_dir,
        device_db_urls=config.core.device_databases,
        echo=config.observability.logging.level == "DEBUG",
    )
    await db_manager.initialize()

    initialize_buffer_backend()
    logger.info("Buffer backend initialized: %s", get_buffer_backend())

    llm_decipher_service = get_llm_decipher()
    profiles = llm_decipher_service.list_profiles()
    logger.info(f"LLM decipher service loaded with profiles: {profiles}")

    orchestrator = get_orchestrator()
    orchestrator.initialize(llm_decipher_service)

    adapter_registry = get_registered_registry()


async def _start_tls_mitm(config: Config) -> None:
    """Start the TLS certificate manager and MITM interception server if enabled."""
    global tls_mitm_server, cert_manager  # noqa: PLW0603

    if not config.tls_decrypt.enabled:
        logger.info("TLS decryption is disabled (enable in config.yaml)")
        return

    try:
        cert_manager = get_cert_manager()
        cert_path = cert_manager.ensure_ca()
        logger.info("TLS CA certificate ready at %s", cert_path)
    except Exception:
        logger.exception("Failed to initialize TLS cert manager")

    if cert_manager:
        try:
            tls_mitm_server = get_tls_mitm_server(
                cert_manager=cert_manager,
                listen_ports=config.tls_decrypt.listen_ports,
                min_tls_version=config.tls_decrypt.min_tls_version,
                max_tls_version=config.tls_decrypt.max_tls_version,
            )
            tls_mitm_server.request_handler = handle_tls_decrypted_request
            tls_mitm_server.response_handler = handle_tls_upstream_response
            tls_mitm_server.request_failure_handler = handle_tls_upstream_failure
            tls_mitm_server.on_device_seen = handle_device_seen
            tls_mitm_server.should_relay_tls = should_relay_tls
            tls_mitm_server.on_handshake_refused = mark_device_untrusted
            tls_mitm_server.resolve_upstream = resolve_upstream
            tls_mitm_server.on_relayed = record_relayed_connection
            await tls_mitm_server.start()
            logger.info("TLS MITM server listening on ports %s", config.tls_decrypt.listen_ports)
        except Exception:
            logger.exception("Failed to start TLS MITM server, TLS interception disabled")


async def _start_dns_and_config_watch(config: Config) -> None:
    """Start DNS interception, discovery query recorder, and config watchers."""
    if config.dns.enabled:
        dns_interceptor = get_dns_interceptor(config)
        if dns_interceptor:
            await dns_interceptor.start()
    else:
        logger.info("DNS interception is disabled (set dns.enabled in config.yaml)")

    dns_recorder = DNSDiscoveryRecorder(
        db_manager,
        max_rows=getattr(db_manager, "DNS_QUERY_LOG_MAX_ROWS", 5000),
    )
    replaced_recorder = set_dns_recorder(dns_recorder)
    if replaced_recorder is not None:
        await replaced_recorder.stop()
    await dns_recorder.start()

    dns_interceptor = get_dns_interceptor()
    if dns_interceptor is not None:
        dns_interceptor.query_recorder = dns_recorder
    logger.info("DNS discovery logging is on (batched every %.0fs)", dns_recorder.flush_interval_s)

    _apply_config(config)
    config_manager.register_callback(_apply_dns_settings)
    config_manager.register_callback(_apply_config)
    config_manager.start_watching()


async def _start_tls_frontend_service(config: Config) -> None:
    """Start the TLS frontend for devices that pin their cloud's certificate.

    Runs after the protocol servers: the front relays decrypted bytes to a backend that must
    already be listening, so starting it first would only produce refused connections.
    """
    global tls_frontend  # noqa: PLW0603

    section = getattr(config, "tls_frontend", None)
    if section is None or not getattr(section, "enabled", False):
        return
    try:
        tls_frontend = await start_tls_frontend(section)
    except Exception:
        logger.exception("Failed to start TLS frontend; pinned devices stay on their cloud")


async def _ensure_capture_bridge() -> Any:
    """Create the shared learning-capture bridge lazily, once producers exist."""
    global connector_capture  # noqa: PLW0603
    if connector_capture is None and orchestrator is not None:
        from core.connectors.capture import ConnectorCaptureBridge  # noqa: PLC0415

        connector_capture = ConnectorCaptureBridge(orchestrator, asyncio.get_running_loop())
    return connector_capture


async def _ensure_exchange_tracker() -> Any:
    """Shared by HA and cloud producers so the same real reply is learned once."""
    global exchange_tracker  # noqa: PLW0603
    bridge = await _ensure_capture_bridge()
    if exchange_tracker is None and bridge is not None:
        from core.connectors.capture import ExchangeTracker  # noqa: PLC0415

        exchange_tracker = ExchangeTracker(bridge.submit)
    return exchange_tracker


def _attach_capture(producer: Any, tracker: Any = None) -> None:
    if tracker is not None:
        attach_tracker = getattr(producer, "set_exchange_tracker", None)
        if callable(attach_tracker):
            attach_tracker(tracker)
            return
    attach = getattr(producer, "set_exchange_recorder", None)
    if connector_capture is not None and callable(attach):
        attach(connector_capture.submit)


async def _start_homeassistant_bridges(config: Config) -> None:
    """Expose intercepted devices to Home Assistant over MQTT discovery.

    Runs after the protocol servers for the same reason as the TLS frontend: the bridge sends
    commands on the local broker, so that broker must already be listening.
    """
    section = getattr(config, "homeassistant", None)
    if section is None or not getattr(section, "enabled", False):
        return
    if not section.devices:
        logger.warning("homeassistant.enabled is set but no device is listed: nothing to expose")
        return

    settings = HomeAssistantSettings(
        host=section.host,
        port=int(section.port),
        username=section.username,
        password=section.password,
        discovery_prefix=section.discovery_prefix,
        local_host=section.local_host,
        local_port=int(section.local_port),
        node_id=section.node_id,
        poll_interval=int(getattr(section, "poll_interval", 0) or 0),
    )
    for device_config in section.devices:
        overrides: dict[str, Any] = {}
        if device_config.state_properties:
            overrides["state_properties"] = dict(device_config.state_properties)
        if device_config.commands:
            overrides["commands"] = {
                key: dict(value) for key, value in device_config.commands.items()
            }
        spec = DeviceSpec(
            device_id=device_config.device_id,
            name=device_config.name,
            uid=device_config.uid,
            model=device_config.model,
            region=device_config.region,
            **overrides,
        )
        bridge = HomeAssistantBridge(settings, spec)
        tracker = await _ensure_exchange_tracker()
        _attach_capture(bridge, tracker)
        try:
            if bridge.start():
                homeassistant_bridges.append(bridge)
            else:
                bridge.set_exchange_tracker(None)
        except Exception:
            bridge.set_exchange_tracker(None)
            with contextlib.suppress(Exception):
                bridge.stop()
            logger.exception(
                "Failed to start the Home Assistant bridge for %s", device_config.device_id
            )


async def _start_connectors(config: Config) -> None:
    """Avvia i connettori: dispositivi a cui *noi* parliamo (Midea in LAN, o presi da HA).

    Non bloccante: un connettore che non trova il suo dispositivo registra l'errore e gli altri
    partono lo stesso.
    """
    global connectors  # noqa: PLW0603

    section = getattr(config, "connectors", None)
    if section is None:
        return
    from core.connectors import build_connectors  # noqa: PLC0415

    built = build_connectors(section)
    if not built:
        return
    await _ensure_capture_bridge()
    active: list[Any] = []
    connectors = active
    for connector in built:
        _attach_capture(connector)
        try:
            connector.start()
        except Exception:
            logger.exception("Connector %s failed to start", connector.name)
            detach = getattr(connector, "set_exchange_recorder", None)
            if callable(detach):
                with contextlib.suppress(Exception):
                    detach(None)
            with contextlib.suppress(Exception):
                connector.stop()
        else:
            active.append(connector)
            logger.info("Connector %s started", connector.name)


async def _stop_connectors() -> None:
    """Detach and stop connectors without closing the shared capture sink."""
    built = list(connectors)
    connectors.clear()
    for connector in built:
        detach = getattr(connector, "set_exchange_recorder", None)
        if callable(detach):
            try:
                detach(None)
            except Exception:
                logger.exception("Connector %s failed to detach capture", connector.name)
        try:
            connector.stop()
        except Exception:
            logger.exception("Connector %s failed to stop", connector.name)


async def _drain_capture() -> None:
    """Finalize the shared sink after every producer has stopped, while the loop is alive."""
    global connector_capture, exchange_tracker  # noqa: PLW0603
    tracker = exchange_tracker
    bridge = connector_capture
    exchange_tracker = None
    connector_capture = None
    if tracker is not None:
        with contextlib.suppress(Exception):
            tracker.set_recorder(None)
    if bridge is not None:
        try:
            await bridge.aclose()
        except Exception:
            logger.exception("Connector capture failed to drain")


async def _stop_homeassistant_bridges() -> None:
    """Detach learning capture, stop bridge threads, and clear pending correlations."""
    built = list(homeassistant_bridges)
    homeassistant_bridges.clear()
    for bridge in built:
        try:
            bridge.set_exchange_tracker(None)
        except Exception:
            logger.exception("Home Assistant bridge failed to detach capture")
        try:
            bridge.stop()
        except Exception:
            logger.exception("Home Assistant bridge failed to stop")


async def _stop_cloud_api_service() -> None:
    """Stop the HTTP server and relay before draining learning capture."""
    global cloud_api_server, cloud_api_task  # noqa: PLW0603
    server = cloud_api_server
    task = cloud_api_task
    cloud_api_server = None
    cloud_api_task = None
    if server is not None:
        try:
            server.should_exit = True
        except Exception:
            logger.exception("Vendor cloud API failed to signal shutdown")
    if task is not None:
        if not task.done():
            try:
                await asyncio.wait_for(task, timeout=5.0)
            except (TimeoutError, asyncio.CancelledError):
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            except Exception:
                logger.exception("Vendor cloud API server stopped with an error")
        else:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                task.result()
    if server is not None:
        relay = getattr(server, "capture_relay", None)
        if relay is not None:
            try:
                relay.set_exchange_tracker(None)
                relay.stop()
            except Exception:
                logger.exception("Vendor cloud API relay failed to stop")


async def _start_cloud_api_service(config: Config) -> None:
    """Serve the vendor HTTP API that integrations expect from a cloud.

    Runs after the protocol servers: the relay inside it sends commands on the local broker.
    """
    global cloud_api_server, cloud_api_task  # noqa: PLW0603

    section = getattr(config, "cloud_api", None)
    if section is None or not getattr(section, "enabled", False):
        return
    if not section.devices:
        logger.warning("cloud_api.enabled is set but no device is listed: nothing to serve")
        return
    if cloud_api_server is not None or cloud_api_task is not None:
        logger.warning("Vendor cloud API is already running")
        return
    settings = CloudApiSettings(
        host=section.host,
        port=int(section.port),
        cert_file=section.cert_file,
        key_file=section.key_file,
        api_host=section.api_host,
        broker_host=section.broker_host,
        broker_port=int(section.broker_port),
        relay_host=section.relay_host,
        relay_port=int(section.relay_port),
        command_timeout=float(section.command_timeout),
        devices=[
            CloudApiDevice(
                device_id=device_config.device_id,
                uid=device_config.uid,
                model=device_config.model,
                region=device_config.region,
                name=device_config.name,
                ver=device_config.ver,
                mac=device_config.mac,
            )
            for device_config in section.devices
        ],
    )
    tracker = await _ensure_exchange_tracker()
    server = None
    try:
        server = await start_cloud_api(settings, capture=tracker)
        cloud_api_server = server
        cloud_api_task = asyncio.create_task(server.serve())
    except Exception:
        if cloud_api_server is server:
            cloud_api_server = None
        relay = getattr(server, "capture_relay", None)
        if relay is not None:
            with contextlib.suppress(Exception):
                relay.set_exchange_tracker(None)
                relay.stop()
        logger.exception("Failed to start the vendor cloud API; integrations will stay offline")


async def _start_protocol_servers(config: Config) -> None:
    """Start background protocol servers (MQTT, CoAP, etc.) if configured."""
    global _protocol_event_loop  # noqa: PLW0603

    protocol_servers_cfg = getattr(config, "protocol_servers", None)
    if not protocol_servers_cfg:
        return

    try:
        proto_mgr = get_protocol_server_manager(protocol_servers_cfg)
        register_standard_plugins(proto_mgr, protocol_servers_cfg, handler=handle_protocol_request)
        discover_server_plugin_entry_points(
            proto_mgr, protocol_servers_cfg, handler=handle_protocol_request
        )
        results = await proto_mgr.start_all()
        for name, status in results.items():
            logger.info("Protocol server %s: %s", name, status)

        _protocol_event_loop = asyncio.get_running_loop()

        def reconcile_protocol_servers(cfg: object) -> None:
            try:
                loop = _protocol_event_loop
                new_pcfg = getattr(cfg, "protocol_servers", None)
                if loop is None or new_pcfg is None or loop.is_closed():
                    return
                coro = proto_mgr.reconcile_config(new_pcfg)
                asyncio.run_coroutine_threadsafe(coro, loop)
            except Exception:
                logger.exception("Failed to reconcile protocol servers")

        config_manager.register_callback(reconcile_protocol_servers)
    except Exception as e:
        logger.error("Failed to initialize protocol servers: %s", e)  # noqa: TRY400


async def _start_watchdog_and_scheduler(config: Config) -> None:
    """Start auto-switch scheduler and optional connection watchdog."""
    global auto_switch_scheduler, connection_watchdog  # noqa: PLW0603

    if db_manager is not None:
        auto_switch_scheduler = AutoSwitchScheduler(db_manager)
        await auto_switch_scheduler.start()
        logger.info("Auto-switch scheduler started")

    watchdog_cfg = config.connection_watchdog
    if watchdog_cfg.enabled:
        try:
            connection_watchdog = ConnectionWatchdog(
                watchdog_cfg,
                state_path=Path(config.core.device_db_dir).parent / "watchdog-state.json",
            )
            await connection_watchdog.start()
            logger.info(
                "Connection watchdog enabled: probe %s every %ds, restart after %d failures",
                watchdog_cfg.probe_url,
                watchdog_cfg.interval,
                watchdog_cfg.max_failures,
            )
        except Exception:
            logger.exception("Failed to start connection watchdog, disabled")
            connection_watchdog = None
    else:
        logger.info("Connection watchdog disabled (config)")


async def refresh_runtime_gauges(
    db: DatabaseManager | None = None,
    reg: MetricsRegistry | None = None,
) -> None:
    """Refresh the Prometheus gauges from live state.

    ``ride_api_buffer_size_bytes`` reports the actual pending (unflushed)
    buffer occupancy, not the configured capacity: it grows as pairs are
    captured and falls on flush/delete. Defaults to the module-level
    ``db_manager`` and ``metrics_registry`` so the scrape worker can call it
    without arguments while tests can inject isolated instances.
    """
    db = db_manager if db is None else db
    reg = metrics_registry if reg is None else reg
    if db is None or reg is None:
        return
    try:
        devices = await db.list_devices()
        pending_bytes = await create_buffer_store(db).get_pending_bytes()
    except Exception:
        logger.exception("Metrics gauge refresh failed")
        return
    reg.device_count.set(len(devices))
    reg.buffer_size_bytes.set(pending_bytes)


async def _start_metrics_and_tracing(config: Config) -> None:
    """Start Prometheus metrics endpoint and OpenTelemetry tracing if enabled."""
    global metrics_server, _metrics_scrape_task, _otel_tracer  # noqa: PLW0603

    metrics_cfg = config.observability.metrics
    if metrics_cfg.enabled:
        try:

            async def _scrape_worker() -> None:
                while True:
                    await refresh_runtime_gauges()
                    await asyncio.sleep(_METRICS_SCRAPE_INTERVAL)

            metrics_server = MetricsServer(metrics_cfg.port, metrics_cfg.path)
            metrics_server.start()
            _metrics_scrape_task = asyncio.create_task(_scrape_worker())
            logger.info(
                "Prometheus metrics enabled at 0.0.0.0:%s%s",
                metrics_cfg.port,
                metrics_cfg.path,
            )
        except Exception:
            logger.exception("Failed to start metrics server, disabling metrics")
            metrics_server = None

    tracing_cfg = config.observability.tracing
    if tracing_cfg.enabled:
        try:
            _otel_tracer = build_tracer(
                exporter_name=tracing_cfg.exporter,
                otlp_endpoint=tracing_cfg.otlp_endpoint,
                sample_rate=tracing_cfg.sample_rate,
            )
            logger.info(
                "OpenTelemetry tracing enabled (exporter=%s, sample_rate=%s)",
                tracing_cfg.exporter,
                tracing_cfg.sample_rate,
            )
        except Exception:
            logger.exception("Failed to initialize tracing, disabled")


async def _shutdown_network_servers() -> None:
    """Stop metrics, protocol servers, TLS MITM, and DNS interception."""
    global _metrics_scrape_task  # noqa: PLW0603

    if metrics_server:
        try:
            metrics_server.stop()
            logger.info("Metrics server stopped")
        except Exception as e:
            logger.error("Error stopping metrics server: %s", e)  # noqa: TRY400

    if _metrics_scrape_task is not None:
        _metrics_scrape_task.cancel()
        _metrics_scrape_task = None

    try:
        proto_mgr = get_protocol_server_manager()
        await proto_mgr.stop_all()
        logger.info("Protocol servers stopped")
    except Exception as e:
        logger.error("Error stopping protocol servers: %s", e)  # noqa: TRY400

    if tls_frontend is not None:
        try:
            await tls_frontend.stop()
            logger.info("TLS frontend stopped")
        except Exception as e:
            logger.error("Error stopping TLS frontend: %s", e)  # noqa: TRY400

    if tls_mitm_server:
        try:
            await tls_mitm_server.stop()
            logger.info("TLS MITM server stopped")
        except Exception as e:
            logger.error("Error stopping TLS MITM server: %s", e)  # noqa: TRY400

    await _stop_dns_services()


async def _stop_dns_services() -> None:
    """Stop DNS interception server and discovery recorder."""
    dns_interceptor = get_dns_interceptor()
    if dns_interceptor:
        dns_interceptor.query_recorder = None
        try:
            await dns_interceptor.stop()
        except Exception as e:
            logger.error("Error stopping DNS interception server: %s", e)  # noqa: TRY400

    dns_recorder = get_dns_recorder()
    if dns_recorder is not None:
        try:
            await dns_recorder.stop()
            set_dns_recorder(None)
        except Exception as e:
            logger.error("Error stopping DNS discovery recorder: %s", e)  # noqa: TRY400


async def _shutdown_services() -> None:
    """Cleanly shut down all background services, schedulers, and storage."""
    config_manager.stop_watching()

    if auto_switch_scheduler:
        try:
            await auto_switch_scheduler.stop()
            logger.info("Auto-switch scheduler stopped")
        except Exception as e:
            logger.error("Error stopping auto-switch scheduler: %s", e)  # noqa: TRY400

    if connection_watchdog is not None:
        try:
            await connection_watchdog.stop()
            logger.info("Connection watchdog stopped")
        except Exception as e:
            logger.error("Error stopping connection watchdog: %s", e)  # noqa: TRY400

    await _stop_cloud_api_service()
    await _stop_homeassistant_bridges()
    await _stop_connectors()
    await _drain_capture()

    await _shutdown_network_servers()

    if orchestrator:
        try:
            await orchestrator.cancel_background_flushes()
        except Exception as e:
            logger.error("Error cancelling background flushes: %s", e)  # noqa: TRY400

        try:
            await orchestrator.prune_stores()
        except Exception as e:
            logger.error("Error pruning correlation stores: %s", e)  # noqa: TRY400

    if llm_decipher_service:
        await llm_decipher_service.close()

    if db_manager:
        await db_manager.close()
        await dispose_memory_db()


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan handler."""
    logger.info("Starting Local Cloud Replacement Proxy...")
    config = config_manager.config

    await _init_core_runtime(config)
    await _start_tls_mitm(config)
    await _start_dns_and_config_watch(config)
    await _start_protocol_servers(config)
    await _start_tls_frontend_service(config)
    await _start_homeassistant_bridges(config)
    await _start_cloud_api_service(config)
    await _start_connectors(config)
    await _start_watchdog_and_scheduler(config)
    await _start_metrics_and_tracing(config)

    logger.info(f"Server started on {config.proxy.host}:{config.proxy.port}")
    if adapter_registry:
        logger.info(f"Registered adapters: {adapter_registry.list_vendors()}")

    yield

    logger.info("Shutting down...")
    await _shutdown_services()
    logger.info("Shutdown complete")


app = FastAPI(
    title="Local Cloud Replacement Proxy",
    description="DNS Interception Proxy that learns device protocols and serves responses locally",
    version="0.2.0",
    lifespan=lifespan,
)

# Restrict CORS to trusted local web UI origins to prevent cross-site request attacks.

_TRUSTED_ORIGINS = ["http://localhost:8911", "http://127.0.0.1:8911"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_TRUSTED_ORIGINS,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# CORS only governs what a page may read back; a cross-site "simple" POST is

# still delivered. Refuse state-changing API calls a browser makes for another

# site (S-17) -- with auth disabled they were the only barrier.

app.add_middleware(CrossSiteRequestGuard, allowed_origins=_TRUSTED_ORIGINS)

# Control-plane authentication: every /api/* route requires the single

# control-plane password (full access, no read-only distinction). See core/security.py.

app.add_middleware(
    ControlPlaneAuthMiddleware,
    get_security_config=lambda: config_manager.config.security,
)

# Body limits (F-09): /api/* bodies are held to proxy.max_request_size, device

# (data-plane) bodies to the larger proxy.max_device_request_size -- the proxy

# route reads them whole into memory, so they cannot be unbounded either.

app.add_middleware(
    MaxBodySizeMiddleware,
    max_size=config_manager.config.proxy.max_request_size,
    data_plane_max_size=config_manager.config.proxy.max_device_request_size,
)

# Security response headers (defense-in-depth against clickjacking, MIME sniffing, XSS)

app.add_middleware(SecurityHeadersMiddleware)

# Web UI assets keep their URL when the file changes: have the browser revalidate them
# (304 on the ETag) instead of running yesterday's JS until someone hard-reloads.

app.add_middleware(WebUiRevalidateMiddleware)


# FastAPI does not map JSONDecodeError from unguarded

# ``await request.json()`` calls to a client error. Without this handler any

# API route that reads a malformed JSON body would surface an unhandled 500.

# Register a dedicated handler so a malformed body yields a clean 400.


@app.exception_handler(json.JSONDecodeError)
async def _json_decode_error_handler(request: Request, exc: json.JSONDecodeError) -> JSONResponse:
    """Return a client-friendly 400 for malformed JSON payloads."""

    del request, exc

    return JSONResponse(status_code=400, content={"error": "Invalid JSON body"})


# ── TLS API Routes ───────────────────────────────────────────────────────────


# ═══════════════════════════════════════════════════════════════════════════════

# Modular Routers

# ═══════════════════════════════════════════════════════════════════════════════


# Register all modular routers

app.include_router(tls_router)

app.include_router(dns_router)

app.include_router(protocols_router)

app.include_router(devices_router)

app.include_router(sniffer_router)

app.include_router(patterns_router)

app.include_router(llm_router)

app.include_router(system_router)

app.include_router(webui_router)

app.include_router(homeassistant_router)

# The resilience endpoints (/api/independence/...) register themselves straight onto
# the app instead of living in a router, so they need an explicit call. Without it the
# paths fall through to the proxy catch-all and answer 503 "Service not ready".
register_resilience_routes(app, lambda: db_manager, lambda: orchestrator)


# Static files for Web UI (registered BEFORE the catch-all proxy route so that

# /static/* is never captured as a {vendor}).

try:
    _static_dir = WEBUI_DIR / "static"

    if _static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")

    else:
        logger.warning("Static dir not found: %s", _static_dir)

except Exception as e:
    logger.warning("Could not mount static files: %s", e)


# Include catch-all reverse proxy router for device vendor traffic
app.include_router(proxy_router)


# ═══════════════════════════════════════════════════════════════════════════════

# MAIN ENTRY POINT

# ═══════════════════════════════════════════════════════════════════════════════


_UVICORN_LOG_LEVELS = frozenset({"critical", "error", "warning", "info", "debug", "trace"})


def main() -> None:
    """Run the server."""

    config = config_manager.config

    lg = config.observability.logging

    setup_logging(level=lg.level, fmt=lg.format, output=lg.output)

    # uvicorn needs one of its own level names; use the level setup_logging

    # actually applied (case-normalised, INFO for an unknown value).

    uvicorn_level = get_log_level().lower()

    if uvicorn_level not in _UVICORN_LOG_LEVELS:
        uvicorn_level = "info"

    # Pass the app object (not the "core.server:app" string): the string

    # import path breaks in PyInstaller bundles where the module is packed and

    # no longer importable by name. Works in both venv and frozen builds.

    uvicorn.run(
        app,
        host=config.proxy.host,
        port=config.proxy.port,
        log_level=uvicorn_level,
        reload=False,
    )


_CANONICAL_MODULE = "core.server"


def publish_entrypoint_module(executing: ModuleType | None = None) -> None:
    """Publish the ``python -m core.server`` instance under its canonical name.

    ``python -m`` executes this file as ``__main__``, so ``sys.modules`` holds no
    ``core.server`` entry. The route modules in ``core/routes/`` reach the live
    runtime with a lazy ``from core import server`` (deferred to break the import
    cycle); without the entry the import machinery executes this file a SECOND
    time and hands the routers that fresh copy, whose globals are all ``None``.
    The visible symptom is a service that logs a clean startup and then answers
    ``503 {"error": "Service not ready"}`` on everything routed that way
    (``/api/devices``, ``/api/llm/*``, ``/api/tls/certs``), i.e. the dashboard
    showing no devices and no LLM profiles.

    Alias the executing module so the process keeps exactly one runtime state.
    This is a no-op when the module was imported normally (tests, PyInstaller
    bundle, ``from core.server import main``).
    """
    module = executing if executing is not None else sys.modules.get(__name__)
    if module is None or sys.modules.get(_CANONICAL_MODULE) is not None:
        return
    sys.modules[_CANONICAL_MODULE] = module
    package = sys.modules.get("core")
    if package is not None and getattr(package, "server", None) is None:
        setattr(package, "server", module)


if __name__ == "__main__":
    publish_entrypoint_module()
    main()
