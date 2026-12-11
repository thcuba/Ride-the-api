"""
Configuration management with hot-reload support.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
import threading
from enum import Enum, StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from watchfiles import Change, watch

from core.backend_names import normalise_backend
from core.modification import ModificationAction

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)


# ── Secret masking for API responses ─────────────────────────────────────────
# What the dashboard sees in place of a stored secret. Sending it back unchanged
# means "keep the current value" (see restore_masked_secrets).
SECRET_MASK = "********"

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
# Config keys holding a secret: exact names, plus anything ending in a secret
# word. ``bypass`` must not match, so a bare ``pass`` suffix is not used.
_SECRET_CONFIG_NAMES = frozenset({"password", "passwd", "pass", "mqttpass", "secret", "token"})
_SECRET_CONFIG_SUFFIXES = (
    "password",
    "passwd",
    "secret",
    "token",
    "apikey",
    "privatekey",
    "credential",
    "credentials",
)


def is_env_reference(value: object) -> bool:
    """True for a ``${ENV_VAR}`` reference: a pointer to a secret, not the secret."""
    return isinstance(value, str) and value.startswith("${") and value.endswith("}")


class MissingSecretError(ValueError):
    """An ``${ENV_VAR}`` reference with nothing behind it.

    Il nome del file e della variabile: quello sì. Il valore, ovviamente no.
    """


def resolve_env_reference(value: object) -> object:
    """Turn ``${ENV_VAR}`` into the secret it points at.

    Il config versionato contiene *dove* sta un segreto, mai il segreto: chiunque cloni il
    repository mette le proprie chiavi nell'ambiente e il file resta identico. Un riferimento non
    risolto solleva un errore chiaro e nominato, invece di diventare una credenziale letterale che
    fallisce piu' tardi in modo incomprensibile.
    """
    if not is_env_reference(value):
        return value
    name = str(value)[2:-1].strip()
    resolved = os.environ.get(name)
    if not resolved:
        raise MissingSecretError(
            f"{name} is not set in the environment (config refers to ${{{name}}})"
        )
    return resolved


def _is_secret_config_key(name: object) -> bool:
    norm = _NON_ALNUM_RE.sub("", str(name).lower())
    return norm in _SECRET_CONFIG_NAMES or norm.endswith(_SECRET_CONFIG_SUFFIXES)


def mask_secrets(data: Any) -> Any:  # noqa: ANN401
    """Copy of a config dump with every stored secret replaced by ``SECRET_MASK``.

    Used for anything the API returns: the control-plane password, LLM API
    keys, bridge passwords and secret-looking adapter settings never leave the
    process in clear. ``${ENV}`` references are kept, since they name where the
    secret lives without revealing it; empty values stay empty.
    """
    if isinstance(data, dict):
        masked: dict = {}
        for key, value in data.items():
            if (
                _is_secret_config_key(key)
                and isinstance(value, str)
                and value
                and not is_env_reference(value)
            ):
                masked[key] = SECRET_MASK
            else:
                masked[key] = mask_secrets(value)
        return masked
    if isinstance(data, list):
        return [mask_secrets(item) for item in data]
    return data


def restore_masked_secrets(incoming: Any, current: Any) -> Any:  # noqa: ANN401
    """Put the current value back wherever ``incoming`` still holds ``SECRET_MASK``.

    A form that round-trips a masked config (load, edit something else, save)
    must not overwrite real secrets with the mask.
    """
    if isinstance(incoming, str) and incoming == SECRET_MASK:
        return current if current is not None else ""
    if isinstance(incoming, dict):
        base_dict = current if isinstance(current, dict) else {}
        return {
            key: restore_masked_secrets(value, base_dict.get(key))
            for key, value in incoming.items()
        }
    if isinstance(incoming, list):
        base_list = current if isinstance(current, list) else []
        return [
            restore_masked_secrets(item, base_list[i] if i < len(base_list) else None)
            for i, item in enumerate(incoming)
        ]
    return incoming


class ContextBufferSizes(int, Enum):
    KB_128 = 131072
    KB_256 = 262144
    KB_512 = 524288
    MB_1 = 1048576
    MB_2 = 2097152
    MB_5 = 5242880
    MB_10 = 10485760


class CoreConfig(BaseModel):
    database_url: str = "sqlite+aiosqlite:///./ridebase/core.db"
    device_db_dir: str = "./ridebase/devices"
    device_databases: dict[str, str] = Field(default_factory=dict)
    default_context_buffer_size: int = 524288  # 512KB default

    # Per-IP overrides: how each known device IP is treated on ingress.
    # Key = source IP (IPv4/v6 string). Values control which database the
    # device uses and how its connection is handled (``auto`` detects whether
    # the traffic should be TLS-decrypted or handled by a known protocol).
    ip_profiles: dict[str, IpProfileConfig] = Field(default_factory=dict)

    # Explicit IP addresses belonging to this host (auto-detected interfaces and loopback
    # are always included).
    own_ips: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _normalize_own_ips(cls, data: Any) -> Any:  # noqa: ANN401
        if isinstance(data, dict):
            if "own_ip" in data and "own_ips" not in data:
                val = data.get("own_ip")
                if isinstance(val, str) and val.strip():
                    data["own_ips"] = [val.strip()]
            elif isinstance(data.get("own_ips"), str):
                val = data["own_ips"].strip()
                data["own_ips"] = [val] if val else []
        return data


class ConnectionType(StrEnum):
    """How a device connection is handled on ingress.

    - AUTO: detect on first bytes — if it looks like a TLS ClientHello it is
      TLS to be decrypted (MITM); if it matches a known protocol (HTTP, MQTT,
      CoAP, Modbus...) the matching handler is used.
    - TLS: always decrypt (MITM).
    - Any known protocol name (http, mqtt, coap, modbus, ...) forces that handler
      without decryption.
    """

    AUTO = "auto"
    TLS = "tls"
    HTTP = "http"
    MQTT = "mqtt"
    COAP = "coap"
    MODBUS = "modbus"


class IpProfileConfig(BaseModel):
    """Per-IP override for database and connection handling."""

    database: str | None = None  # URL override; None -> default per-device DB
    connection: ConnectionType = ConnectionType.AUTO
    bypass: bool = False  # True -> forward this IP to the cloud without analysis


class BufferConfig(BaseModel):
    """Transient capture buffer storage backend.

    ``disk`` (default) keeps buffered pairs on durable storage (device DB);
    ``memory`` keeps them in a process-shared in-memory SQLite engine (RAM).
    The active backend can also be switched at runtime via the settings API /
    dashboard toggle, which persists the choice for the next start.
    """

    backend: str = "disk"

    @field_validator("backend")
    @classmethod
    def _normalise_backend(cls, value: str) -> str:
        """Accept the documented spellings, and refuse an unknown one by name.

        A silent fallback here is how an operator ends up believing captures survive a
        restart while the proxy quietly runs the volatile backend.
        """
        canonical = normalise_backend(value)
        if canonical is None:
            raise ValueError(
                f"buffer.backend must be 'disk' (SQLite, survives a restart) or 'memory' "
                f"(RAM), got {value!r}"
            )
        return canonical


class TLSConfig(BaseModel):
    enabled: bool = True
    cert_file: str = "./certs/ride-api.pem"
    key_file: str = "./certs/ride-api.key"


class FallbackConfig(BaseModel):
    enabled: bool = True
    timeout: int = 10
    retry_count: int = 2
    confidence_threshold: float = 0.7


class ProxyConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8911
    tls: TLSConfig = Field(default_factory=TLSConfig)
    request_timeout: int = 30
    max_request_size: int = 1048576
    # Body cap for device (data-plane) requests, which the proxy reads whole
    # into memory; 0 disables it. max_request_size covers /api/* only.
    max_device_request_size: int = 16 * 1024 * 1024
    fallback: FallbackConfig = Field(default_factory=FallbackConfig)


class SecurityConfig(BaseModel):
    """Control-plane authentication and hardening.

    When ``auth_enabled`` is true (default), every ``/api/*`` route requires
    the control-plane ``password``. It is sent via the ``X-API-Key`` header or
    ``Authorization: Bearer ***`` and grants full access (reads and writes) —
    there is no read-only vs admin distinction.

    If ``password`` is left empty while auth is enabled, the control plane is
    locked and the API and UI ask the operator to set ``security.password`` in
    ``config.yaml`` and restart — no ephemeral keys are generated.
    """

    auth_enabled: bool = True
    password: str = ""


class CloudConfig(BaseModel):
    api_endpoint: str = ""
    mqtt_endpoint: str = ""
    mqtt_port: int = 8883


class AdapterConfig(BaseModel):
    class_name: str = Field(default="", alias="class")
    # Vendor-specific extra config
    extra: dict[str, Any] = Field(default_factory=dict)


class VendorConfig(BaseModel):
    enabled: bool = True
    cloud: CloudConfig = Field(default_factory=CloudConfig)
    adapter: AdapterConfig = Field(default_factory=AdapterConfig)


class ModelDefaults(BaseModel):
    example: dict[str, str] = Field(
        default_factory=lambda: {
            "ac": "example_ac_v1.onnx",
            "heat_pump": "example_hp_v1.onnx",
        }
    )


class InferenceConfig(BaseModel):
    batch_size: int = 1
    intra_op_threads: int = 2
    inter_op_threads: int = 2
    execution_providers: list[str] = Field(default_factory=lambda: ["CPUExecutionProvider"])


class HotReloadConfig(BaseModel):
    enabled: bool = True
    check_interval: int = 30


class ModelsConfig(BaseModel):
    registry_path: str = "models"
    defaults: ModelDefaults = Field(default_factory=ModelDefaults)
    inference: InferenceConfig = Field(default_factory=InferenceConfig)
    hot_reload: HotReloadConfig = Field(default_factory=HotReloadConfig)


class OnlineLearningConfig(BaseModel):
    enabled: bool = True
    buffer_size: int = 1000
    update_interval: int = 3600
    min_samples_for_update: int = 100


class PolicyConfig(BaseModel):
    evaluation_interval: int = 60
    default_policy: str = "pid_thermal"


class ControlConfig(BaseModel):
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    online_learning: OnlineLearningConfig = Field(default_factory=OnlineLearningConfig)


class LoggingConfig(BaseModel):
    level: str = "INFO"
    format: str = "json"
    output: str = "stdout"


class MetricsConfig(BaseModel):
    enabled: bool = True
    port: int = 9090
    path: str = "/metrics"


class TracingConfig(BaseModel):
    enabled: bool = True
    exporter: str = "console"
    otlp_endpoint: str = "http://localhost:4317"
    sample_rate: float = 0.1


class HealthCheckConfig(BaseModel):
    enabled: bool = True
    port: int = 8080
    path: str = "/health"


class ObservabilityConfig(BaseModel):
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    metrics: MetricsConfig = Field(default_factory=MetricsConfig)
    tracing: TracingConfig = Field(default_factory=TracingConfig)
    health_check: HealthCheckConfig = Field(default_factory=HealthCheckConfig)


#: Exclusions shipped as defaults. They are **soft**: they yield to a name a
#: registered adapter explicitly claims, so shipping an adapter is still enough to
#: make its service interceptable (the ``shelly-*.local`` family lives inside
#: ``*.local``). An exclusion written by the operator is hard and wins over
#: everything, adapter claims included, because overriding what someone typed by
#: hand is exactly the kind of silence this project avoids.
DEFAULT_DNS_EXCLUSIONS: tuple[str, ...] = (
    "ntp.*",
    "time.*",
    "ocsp.*",
    "crl.*",
    "*.local",
    "*.lan",
    "*.localdomain",
)


class DNSConfig(BaseModel):
    """DNS interception server and the upstream resolvers it forwards to."""

    enabled: bool = Field(
        default=False,
        description="Run the DNS interception server (opt-in: binds a privileged port)",
    )
    listen_host: str = "0.0.0.0"
    listen_port: int = Field(
        default=53,
        description="Port 53 needs CAP_NET_BIND_SERVICE (setcap) or root",
    )
    intercept: list[str] = Field(
        default_factory=list,
        description=(
            "Names answered with this proxy's address: exact names or '*.domain' "
            "wildcards. Anything not listed is forwarded to the upstream resolvers."
        ),
    )
    intercept_all: bool = Field(
        default=False,
        description=(
            "Answer EVERY name with this proxy's address, so every device that uses "
            "this host as its resolver reaches the proxy (the way to fill the capture "
            "buffer without listing domains one by one). Off by default: it must be a "
            "deliberate choice, and 'exclude' is what keeps it from touching names "
            "that have nothing to do with device learning. It never applies to the "
            "proxy's own queries (loopback client): answering our own resolution with "
            "our own address would be a loop, not a capture."
        ),
    )
    exclude: list[str] = Field(
        default_factory=lambda: list(DEFAULT_DNS_EXCLUSIONS),
        description=(
            "Names never answered by the proxy and always forwarded. The ones you write "
            "here win over everything ('intercept', 'intercept_all' and even a name a "
            "registered adapter claims), because an exclusion typed by hand must mean "
            "what it says. The values shipped by default are soft instead: they yield "
            "to a name an adapter explicitly claims, so shipping an adapter is still "
            "enough to make its service interceptable -- the 'shelly-*.local' family "
            "lives inside the default '*.local'. Time/OCSP/CRL and local names are here "
            "by default: hijacking them only breaks devices without teaching anything."
        ),
    )
    answer_ip: str = Field(
        default="",
        description="Address returned for intercepted names; empty = detect the LAN address",
    )
    answer_ttl: int = Field(default=60, description="TTL of the answers we synthesise")
    forward_timeout: float = Field(default=5.0, description="Per-upstream timeout, seconds")

    dns_servers: list[str] = Field(
        default_factory=lambda: ["8.8.8.8", "1.1.1.1"],
        description="Upstream IPv4 DNS servers (tried in order)",
    )
    dns_servers_v6: list[str] = Field(
        default_factory=lambda: [
            "2001:4860:4860::8888",
            "2606:4700:4700::1111",
        ],
        description="Upstream IPv6 DNS servers (tried in order)",
    )
    pihole_custom_dns: str = ""
    adguard_rewrites: str = ""


class TrafficRule(BaseModel):
    name: str = ""
    scope: str = "local"
    match_type: str = "cidr"
    match_value: str = ""
    action: str = "intercept"
    priority: int = 0
    enabled: bool = True


class TrafficSelectionConfig(BaseModel):
    default_action: str = "intercept"
    rules: list[TrafficRule] = Field(default_factory=list)


class LLMDecipherProfile(BaseModel):
    base_url: str = ""
    api_key: str = ""
    model_id: str = ""
    prompt_template: str = ""
    # Declared so values written in config.yaml are kept: an undeclared field
    # is dropped on load, and the service silently fell back to its defaults.
    enabled: bool = True
    timeout: int = Field(default=30, description="Per-request timeout in seconds")
    max_retries: int = Field(
        default=2, description="Retries after the first attempt (transient errors only)"
    )
    max_tokens: int = Field(
        default=2048,
        description=(
            "Ceiling on the tokens a single completion may generate. A model that does not "
            "honour the requested JSON format keeps generating until the context or the "
            "client timeout stops it, so every call costs the timeout plus its retries. "
            "0 = do not send the parameter."
        ),
    )


class LLMDecipherConfig(BaseModel):
    enabled: bool = True
    default_profile: str = "default"
    profiles: dict[str, LLMDecipherProfile] = Field(default_factory=dict)
    # Purpose → profile binding. Each purpose (see ``LLMDecipherService.TASKS``)
    # may be served by a dedicated profile — e.g. a cheap local model for the
    # buffer flush and a stronger one to validate weak matches. An empty or
    # missing entry falls back to ``default_profile``. Normally managed at
    # runtime through the LLM settings API, which both UIs edit.
    task_profiles: dict[str, str] = Field(default_factory=dict)


class ModificationRule(BaseModel):
    """A single modification rule.

    Supports both the legacy field set (``match_type``/``match_value``/
    ``target_field``/``target_value``) and the engine-native field set
    (``match_vendor``/``match_intent``/``action_params``...). The engine
    translates legacy rules to the native format at load time. All fields
    are stored as a superset so the config round-trip preserves every value.
    """

    name: str = ""
    scope: str = "local"
    match_type: str = "hostname"
    match_value: Any = None
    action: ModificationAction = ModificationAction.MODIFY
    target_field: str = ""
    target_value: Any = None
    priority: int = 0
    enabled: bool = True

    # Engine-native fields
    match_vendor: str | None = None
    match_device_type: str | None = None
    match_intent: str | None = None
    match_field_path: str | None = None
    match_headers: dict[str, str] | None = None
    match_method: str | None = None
    match_path_pattern: str | None = None
    action_params: dict[str, Any] = Field(default_factory=dict)
    direction: str = "request"

    model_config = ConfigDict(extra="allow")


class ModificationConfig(BaseModel):
    enabled: bool = True
    rules: list[ModificationRule] = Field(default_factory=list)


class CorrelationHTTPConfig(BaseModel):
    method: str = "connection"
    correlation_header: str = "X-Request-ID"
    keep_alive_timeout: int = 30


class CorrelationMQTTConfig(BaseModel):
    method: str = "topic_sequence"
    qos_tracking: bool = True
    retain_handling: str = "include"


class CorrelationCoAPConfig(BaseModel):
    method: str = "message_id"
    confirmable_timeout: int = 5


class CorrelationConfig(BaseModel):
    enabled: bool = True
    http: CorrelationHTTPConfig = Field(default_factory=CorrelationHTTPConfig)
    mqtt: CorrelationMQTTConfig = Field(default_factory=CorrelationMQTTConfig)
    coap: CorrelationCoAPConfig = Field(default_factory=CorrelationCoAPConfig)
    store_pairs: bool = True
    max_pairs_per_device: int = 10000
    pair_ttl_hours: int = 168


class LearningConfig(BaseModel):
    enabled: bool = True
    default_mode: str = "learning"  # learning | production | hybrid
    default_match_threshold: float = 0.85
    auto_switch_to_production: bool = False
    min_patterns_for_production: int = 10
    min_match_rate_for_production: float = 80.0
    # When True, production mode serves responses exclusively from the local
    # database — no implicit cloud fallback. Unmatched requests return a
    # conclusive error instead of forwarding to the vendor cloud.
    production_no_fallback: bool = False
    # When True, unmatched requests in production/hybrid mode return a special
    # "forward to cloud" signal (X-Action: forward) instead of calling
    # adapter.forward_to_cloud() internally. Intended for deployments behind a
    # reverse proxy (nginx) that routes the request to the real cloud directly.
    signal_forward_to_cloud: bool = False


class PinningBypassConfig(BaseModel):
    """Per-vendor guidance for manual certificate-pinning handling.

    The value is configuration metadata; it does not alter client-side TLS
    validation or make the proxy decrypt a rejected certificate.
    """

    strategy: str = "mitm_proxy"  # metadata: mitm_proxy | frida | disable_pin_check


class TLSDecryptConfig(BaseModel):
    """TLS Decryption / MITM engine configuration."""

    enabled: bool = False  # disabled by default
    listen_ports: list[int] = Field(default_factory=lambda: [443, 8443])
    ca_cert_path: str = "./certs/ca.pem"
    ca_key_path: str = "./certs/ca.key"
    device_certs_dir: str = "./data/device_certs"
    external_certs_dir: str = "./data/external_certs"
    pinning_bypass: dict[str, PinningBypassConfig] = Field(default_factory=dict)
    min_tls_version: str = "TLSv1.2"
    max_tls_version: str = "TLSv1.3"


# ── Protocol Server Configs ─────────────────────────────────────────────────────


class MQTTRespondConfig(BaseModel):
    """Answers the calls a device makes to its cloud (see ``core.device_responder``).

    A connected device does not only publish: it asks for the time, an upload URL, an
    acknowledgement, and waits on its result topic. Without an answer it stays connected but
    never considers itself in the cloud. Disabled by default: silence is the previous
    behaviour and must stay reachable.
    """

    enabled: bool = False
    # Where replies go. Placeholders come from the topic pattern of the incoming call.
    result_topic: str = "/result/{device_id}/"
    # Method name -> generic handler key: "ack", "time", "upload_urls", "upload_url".
    methods: dict[str, str] = Field(default_factory=dict)
    # Used to build upload URLs the device will call back on; empty means local:// placeholders.
    advertise_host: str = ""
    upload_http_port: int = 0


class MQTTServerConfig(BaseModel):
    """MQTT broker server configuration."""

    enabled: bool = True
    host: str = "0.0.0.0"
    port: int = 1883
    port_tls: int = 8883
    tls_enabled: bool = False
    respond: MQTTRespondConfig = Field(default_factory=MQTTRespondConfig)
    max_packet_size: int = 268435  # 256KB
    topic_filters: list[str] = Field(default_factory=lambda: ["#"])
    upstream_host: str | None = None
    upstream_port: int = 1883
    upstream_tls: bool = False
    upstream_username: str | None = None
    upstream_password: str | None = None
    auto_upstream: bool = True


class CoAPServerConfig(BaseModel):
    """CoAP server configuration."""

    enabled: bool = True
    host: str = "0.0.0.0"
    port: int = 5683
    dtls_enabled: bool = False
    dtls_port: int = 5684
    max_pdu_size: int = 1024
    upstream_url: str | None = None
    auto_upstream: bool = True
    connect_timeout: float = 5.0


class ModbusServerConfig(BaseModel):
    """Modbus TCP server configuration."""

    enabled: bool = True
    host: str = "0.0.0.0"
    port: int = 502
    unit_id: int = 1
    tls_enabled: bool = False
    tls_port: int = 802
    holding_registers: dict[str, int] = Field(default_factory=dict)
    coil_registers: dict[str, int] = Field(default_factory=dict)


class WebSocketServerConfig(BaseModel):
    """WebSocket server configuration."""

    enabled: bool = True
    host: str = "0.0.0.0"
    port: int = 9000
    path: str = "/ws"
    max_message_size: int = 1048576  # 1MB
    tls_enabled: bool = False
    upstream_url: str | None = None
    auto_upstream: bool = True
    upstream_ssl: bool | None = None
    connect_timeout: float = 10.0


class RawTCPServerConfig(BaseModel):
    """Raw TCP server configuration."""

    enabled: bool = True
    host: str = "0.0.0.0"
    port: int = 9100
    buffer_size: int = 4096
    idle_timeout: int = 300
    protocol_detect: bool = True


class HTTP2ServerConfig(BaseModel):
    """HTTP/2 server configuration."""

    enabled: bool = False
    host: str = "0.0.0.0"
    port: int = 443
    cleartext_port: int = 8080  # h2c
    tls_enabled: bool = True
    upstream_url: str | None = None
    auto_upstream: bool = True
    connect_timeout: float = 10.0


class ZigbeeBridgeConfig(BaseModel):
    """Zigbee bridge (Zigbee2MQTT) configuration."""

    enabled: bool = False
    mqtt_host: str = "localhost"
    mqtt_port: int = 1883
    mqtt_user: str = ""
    mqtt_pass: str = ""
    topic_prefix: str = "zigbee2mqtt"
    reconnect_interval: int = 10


class ZWaveBridgeConfig(BaseModel):
    """Z-Wave bridge (Z-Wave JS UI) configuration."""

    enabled: bool = False
    connection_type: str = "mqtt"  # mqtt | ws
    host: str = "localhost"
    port: int = 1883
    ws_port: int = 3000
    mqtt_user: str = ""
    mqtt_pass: str = ""


class MatterBridgeConfig(BaseModel):
    """Matter bridge (Matter.js) configuration."""

    enabled: bool = False
    host: str = "0.0.0.0"
    controller_port: int = 5540
    fabric_id: int = 1
    vendor_id: int = 65521


class TLSFrontendListenerConfig(BaseModel):
    """A port that presents one TLS identity and relays the decrypted stream to a backend.

    Exists for devices that pin the certificate of their cloud: a locally generated CA is
    refused, so the only workable answer is to present the identity the device trusts and let
    the protocol server behind it keep doing its job. One listener carries one identity; a
    second name is a second listener on its own port, because certificate selection by SNI is
    not reliable through Python's ``ssl`` on top of asyncio.
    """

    name: str = ""
    enabled: bool = True
    description: str = ""
    listen_host: str = "0.0.0.0"
    listen_port: int = 0
    backend_host: str = "127.0.0.1"
    backend_port: int = 1883
    cert_file: str = ""
    key_file: str = ""
    # Documentation only: which names this identity is meant for, shown in the status report.
    hostnames: list[str] = Field(default_factory=list)
    require_client_cert: bool = False


class TLSFrontendConfig(BaseModel):
    """TLS frontend: serve supplied identities in front of an existing backend listener.

    Nothing here is vendor specific: a listener is a port, a certificate pair and a backend.
    """

    enabled: bool = False
    listeners: list[TLSFrontendListenerConfig] = Field(default_factory=list)


class ProtocolServersConfig(BaseModel):
    """All protocol server configurations."""

    mqtt: MQTTServerConfig = Field(default_factory=MQTTServerConfig)
    coap: CoAPServerConfig = Field(default_factory=CoAPServerConfig)
    modbus: ModbusServerConfig = Field(default_factory=ModbusServerConfig)
    websocket: WebSocketServerConfig = Field(default_factory=WebSocketServerConfig)
    raw_tcp: RawTCPServerConfig = Field(default_factory=RawTCPServerConfig)
    http2: HTTP2ServerConfig = Field(default_factory=HTTP2ServerConfig)
    zigbee_bridge: ZigbeeBridgeConfig = Field(default_factory=ZigbeeBridgeConfig)
    zwave_bridge: ZWaveBridgeConfig = Field(default_factory=ZWaveBridgeConfig)
    matter_bridge: MatterBridgeConfig = Field(default_factory=MatterBridgeConfig)


class ConnectionWatchdogConfig(BaseModel):
    """Auto-heal when the process can no longer make outgoing HTTP calls.

    Long-running installs occasionally get into a state where every outbound
    HTTP request fails with ``Connection error.`` (httpx.TransportError) while
    local listeners keep serving and the same calls succeed from a shell. Only a
    process restart clears it. The watchdog periodically probes an outbound URL
    with a FRESH client and, after ``max_failures`` consecutive failures, restarts
    itself via ``restart_command`` (then cools down for ``cooldown`` seconds).

    ``restart_command`` defaults to the standard systemd user unit; set it to an
    empty list to disable the restart (the watchdog then only logs) or point it
    at any non-interactive restart command.
    """

    enabled: bool = True
    interval: int = 60  # seconds between probes
    timeout: int = 10  # per-probe HTTP timeout
    max_failures: int = 5  # consecutive transport failures before restart
    probe_url: str = "http://api.openai.com/v1/models"
    restart_command: list[str] = Field(
        default_factory=lambda: ["systemctl", "--user", "restart", "ride-the-api"]
    )
    cooldown: int = 600  # seconds to wait before allowing another restart


class HomeAssistantDeviceConfig(BaseModel):
    """One device to expose to Home Assistant.

    ``state_properties`` and ``commands`` are the deployment's facts: which ``siid``/``piid``
    carries the battery, which ``siid``/``aiid`` starts a cleaning. They are not derivable and
    are not guessed — an unmapped command is refused rather than sent to the hardware.
    """

    device_id: str
    name: str = "Vacuum"
    uid: str = ""
    model: str = ""
    region: str = ""
    state_properties: dict[str, str] = Field(default_factory=dict)
    commands: dict[str, dict[str, int]] = Field(default_factory=dict)


class MideaDeviceConfig(BaseModel):
    """One Midea appliance on the LAN.

    ``token`` and ``key`` are per-device and come from the Midea cloud **once** (MSmartHome,
    NetHomePlus or Meiju); after that the cloud is not needed. Without them a V3 device answers
    nothing, so an empty pair is refused at startup rather than silently never working.
    """

    device_id: int
    ip: str
    token: str = ""
    key: str = ""
    name: str = ""
    port: int = 6445
    device_type: int = 0xAC
    protocol: int = 3
    model: str = ""
    subtype: int = 1
    customize: str = ""
    poll_interval: int = 30


class MideaConnectorConfig(BaseModel):
    """ride-the-api talks to Midea appliances directly, no cloud in the middle."""

    enabled: bool = False
    devices: list[MideaDeviceConfig] = Field(default_factory=list)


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


class MovaRobotConfig(BaseModel):
    """One MOVA or Dreame robot, reachable on its own broker.

    ``did`` is the robot's device id as it puts it in its own topics; ``password`` is the
    per-device credential it was paired with, and is never logged. ``ca_file`` is the chain the
    robot accepts: the vendor pins a private root, so the chain is the user's to supply and this
    repository does not ship one.
    """

    device_id: str
    did: int
    host: str
    port: int = 19974
    name: str = ""
    model: str = ""
    vendor: str = "MOVA"
    username: str = ""
    password: str = ""
    ca_file: str = ""
    profile_id: str = ""
    poll_interval: int = 60


class MovaConnectorConfig(BaseModel):
    """Robots of the MOVA/Dreame family, spoken to directly over their own MQTT broker."""

    enabled: bool = False
    devices: list[MovaRobotConfig] = Field(default_factory=list)


class ConnectorsConfig(BaseModel):
    """Devices ride-the-api talks *to*, instead of waiting to be talked to.

    ``extra="allow"`` on purpose: un connettore installato come pacchetto separato porta la propria
    sezione di configurazione senza che questo file debba conoscerla.
    """

    model_config = ConfigDict(extra="allow")

    midea: MideaConnectorConfig = Field(default_factory=MideaConnectorConfig)
    mova: MovaConnectorConfig = Field(default_factory=MovaConnectorConfig)
    homeassistant: list[HomeAssistantImportConfig] = Field(default_factory=list)


class HomeAssistantConfig(BaseModel):
    """Expose locally-intercepted devices to Home Assistant via MQTT discovery."""

    enabled: bool = False
    host: str = ""
    port: int = 1883
    username: str | None = None
    password: str | None = None
    discovery_prefix: str = "homeassistant"
    local_host: str = "127.0.0.1"
    local_port: int = 1883
    node_id: str = "ride_the_api"
    poll_interval: int = 60
    devices: list[HomeAssistantDeviceConfig] = Field(default_factory=list)


class CloudApiDeviceConfig(BaseModel):
    """A device as the vendor cloud API will describe it."""

    device_id: str
    name: str = "Robot"
    # masterUid: must be the uid the device puts in its own topics, or the integration
    # subscribes to a topic nobody writes to.
    uid: str = ""
    model: str = ""
    region: str = "eu"
    ver: str = ""
    mac: str = "00:00:00:00:00:00"


class CloudApiConfig(BaseModel):
    """The vendor HTTP cloud API, for Home Assistant integrations that expect one.

    Off by default. ``broker_host`` is what the integration is told to connect to
    (``bindDomain``): our own broker, so state needs no translation.
    """

    enabled: bool = False
    host: str = "0.0.0.0"
    port: int = 13267
    cert_file: str = ""
    key_file: str = ""
    api_host: str = ""
    broker_host: str = ""
    broker_port: int = 1883
    relay_host: str = "127.0.0.1"
    relay_port: int = 1883
    command_timeout: float = 15.0
    devices: list[CloudApiDeviceConfig] = Field(default_factory=list)


class Config(BaseModel):
    core: CoreConfig = Field(default_factory=CoreConfig)
    buffer: BufferConfig = Field(default_factory=BufferConfig)
    proxy: ProxyConfig = Field(default_factory=ProxyConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    vendors: dict[str, VendorConfig] = Field(default_factory=dict)
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    control: ControlConfig = Field(default_factory=ControlConfig)
    observability: ObservabilityConfig = Field(default_factory=ObservabilityConfig)
    dns: DNSConfig = Field(default_factory=DNSConfig)
    traffic_selection: TrafficSelectionConfig = Field(default_factory=TrafficSelectionConfig)
    llm_decipher: LLMDecipherConfig = Field(default_factory=LLMDecipherConfig)
    modification: ModificationConfig = Field(default_factory=ModificationConfig)
    correlation: CorrelationConfig = Field(default_factory=CorrelationConfig)
    learning: LearningConfig = Field(default_factory=LearningConfig)
    tls_decrypt: TLSDecryptConfig = Field(default_factory=TLSDecryptConfig)
    protocol_servers: ProtocolServersConfig = Field(default_factory=ProtocolServersConfig)
    tls_frontend: TLSFrontendConfig = Field(default_factory=TLSFrontendConfig)
    homeassistant: HomeAssistantConfig = Field(default_factory=HomeAssistantConfig)
    cloud_api: CloudApiConfig = Field(default_factory=CloudApiConfig)
    connectors: ConnectorsConfig = Field(default_factory=ConnectorsConfig)
    connection_watchdog: ConnectionWatchdogConfig = Field(default_factory=ConnectionWatchdogConfig)

    @model_validator(mode="before")
    @classmethod
    def _lift_nested_buffer(cls, data: Any) -> Any:  # noqa: ANN401
        """Accept ``buffer`` written under ``core:`` (as older config.yaml files have it).

        The shipped config.yaml used to indent the ``buffer:`` block under
        ``core:``, where it was silently ignored: the backend chosen there never
        applied and an invalid name never raised. The top-level ``buffer``
        wins when both are present.
        """
        if not isinstance(data, dict):
            return data
        core = data.get("core")
        if isinstance(core, dict) and "buffer" in core:
            core = dict(core)
            nested = core.pop("buffer")
            data = {**data, "core": core}
            if "buffer" not in data:
                data["buffer"] = nested
        return data


class ConfigManager:
    """Manages configuration with hot-reload support."""

    def __init__(self, config_path: str | Path = "config/config.yaml") -> None:
        self.config_path = Path(config_path)
        self._config: Config | None = None
        self._lock = threading.RLock()
        self._callbacks: list[Callable[[Config], Any]] = []
        self._watch_thread: threading.Thread | None = None
        self._stop_watch = threading.Event()
        # Digest of the last content this process wrote, so the file watcher can tell
        # our own atomic save from an edit made outside the process.
        self._last_written_digest: str | None = None

    def load(self) -> Config:
        """Load configuration from file."""
        with self._lock:
            if not self.config_path.exists():
                raise FileNotFoundError(f"Config file not found: {self.config_path}")

            with self.config_path.open(encoding="utf-8") as f:
                data = yaml.safe_load(f)

            config = Config(**data)
            self._config = config
            return config

    def set_ip_profile_bypass(self, ip: str, bypass: bool) -> bool:
        """Set/clear ``ip_profiles[ip].bypass`` and persist to the config file.

        Mutates the in-memory config, writes the file atomically and notifies the
        registered consumers. Returns True on success.
        """
        with self._lock:
            cfg = self.config.model_copy(deep=True)
            profile = cfg.core.ip_profiles.get(ip, IpProfileConfig())
            profile.bypass = bypass
            cfg.core.ip_profiles[ip] = profile
        return self._write(cfg)

    def set_dns_settings(
        self,
        *,
        intercept: list[str] | None = None,
        intercept_all: bool | None = None,
        exclude: list[str] | None = None,
    ) -> bool:
        """Persist the DNS interception settings (intercept list, "all", exclude).

        Called by the DNS discovery API when an operator promotes a discovered
        hostname to an intercepted one, or flips ``intercept_all``. Only the
        arguments that are not ``None`` are touched, so the UI updates one field
        without resending (and risking) the others. Mutates the in-memory config,
        writes the file atomically and notifies the registered consumers. Returns
        True on success.
        """
        with self._lock:
            cfg = self.config.model_copy(deep=True)
            if intercept is not None:
                cfg.dns.intercept = [str(item).strip() for item in intercept if str(item).strip()]
            if intercept_all is not None:
                cfg.dns.intercept_all = bool(intercept_all)
            if exclude is not None:
                cfg.dns.exclude = [str(item).strip() for item in exclude if str(item).strip()]
        return self._write(cfg)

    def set_security_password(self, password: str) -> bool:
        """Persist the control-plane ``security.password`` back to the config.

        Mutates the in-memory config, writes the file atomically and notifies the
        registered consumers. Returns True on success.
        """
        with self._lock:
            cfg = self.config.model_copy(deep=True)
            cfg.security.password = password
        return self._write(cfg)

    def set_protocol_server_enabled(self, name: str, enabled: bool) -> bool:
        """Set/clear ``protocol_servers.<name>.enabled`` and persist to disk.

        Called by the protocol-server start/stop API so a server toggled on in
        the dashboard survives a restart (``start_all()`` boots whatever has
        ``enabled: true``). Mutates the in-memory config, writes the file
        atomically and notifies the registered consumers. Returns True on success.
        """
        with self._lock:
            cfg = self.config.model_copy(deep=True)
            sub = getattr(cfg.protocol_servers, name, None)
            if sub is None:
                return False
            sub.enabled = bool(enabled)
        return self._write(cfg)

    def update_config(self, data: dict) -> bool:
        """Replace the full config after validation; atomically persist.

        The control-plane ``security.password`` is preserved across updates:
        if the incoming data omits the ``security`` section or sends an empty
        password, the current password is kept so it never changes after a
        config update.
        """
        with self._lock:
            current = self.config
            if "security" not in data:
                data = {**data, "security": current.security.model_dump(mode="json")}
            else:
                security = dict(data["security"])
                if not security.get("password"):
                    security["password"] = current.security.password
                data = {**data, "security": security}
            new_config = Config(**data)
        return self._write(new_config)

    def _write(self, config: Config | None = None) -> bool:
        """Atomically persist a candidate config, activate it, then notify consumers.

        The temporary file is created with mode ``0600`` because the YAML may
        contain the control-plane password and LLM API keys. The live config is
        swapped only after the durable file replacement succeeds, so a failed
        save cannot leave this process running with settings that disappear on
        restart.

        A failed save returns ``False`` before notifying anybody: nothing was
        written, so nothing changed. Callers must therefore call this **outside**
        their own ``self._lock`` block, or the callbacks would run while the
        config lock is still held by the saving thread.
        """
        tmp_name: str | None = None
        try:
            with self._lock:
                candidate = config if config is not None else self.config
                content = yaml.safe_dump(
                    candidate.model_dump(mode="json", by_alias=False),
                    default_flow_style=False,
                    allow_unicode=True,
                    sort_keys=False,
                )
                self.config_path.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(
                    dir=str(self.config_path.parent),
                    prefix=f".{self.config_path.name}.",
                    suffix=".tmp",
                )
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                    f.write(content)
                    f.flush()
                    os.fsync(f.fileno())
                Path(tmp_name).replace(self.config_path)
                tmp_name = None
                self._config = candidate
                self._last_written_digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
                try:
                    from core.upstream_resolver import invalidate_self_addresses  # noqa: PLC0415

                    invalidate_self_addresses()
                except Exception:
                    pass
        except Exception:  # noqa: BLE001 - persist failure should not crash
            logger.exception("ConfigManager: failed to persist config to %s", self.config_path)
            if tmp_name is not None:
                try:
                    Path(tmp_name).unlink(missing_ok=True)
                except OSError:
                    logger.warning("ConfigManager: could not remove temporary config %s", tmp_name)
            return False
        # Notify outside the lock: a callback reads the config and may be slow, and it
        # must not hold the writer's lock meanwhile. This is the only place the active
        # config changes, so it is the only place that has to notify. Before, a save
        # from the control plane updated the config silently and the file watcher was
        # the sole notifier — neither synchronous nor reliable: watchfiles may not see
        # the atomic `replace` at all, and if the watcher is not running (or the
        # filesystem does not emit events) every component keeps using the previous
        # config until a restart.
        self._notify_callbacks()
        return True

    @property
    def config(self) -> Config:
        """Get current configuration (loads if not loaded).

        Uses atomic attribute read for the common case (already loaded)
        to avoid lock contention on every access.
        """
        c = self._config
        if c is None:
            with self._lock:
                if self._config is None:
                    return self.load()
                return self._config
        return c

    def get_vendor_config(self, vendor: str) -> VendorConfig | None:
        """Get vendor-specific configuration."""
        return self.config.vendors.get(vendor)

    def register_callback(self, callback: Callable[[Config], Any]) -> None:
        """Register callback for config changes."""
        with self._lock:
            self._callbacks.append(callback)

    def _notify_callbacks(self) -> None:
        """Notify all callbacks of config change."""
        with self._lock:
            # Snapshot under lock, then invoke outside the lock so a slow or
            # re-entrant callback cannot block reloads or registration.
            callbacks = list(self._callbacks)
            config = self._config
        if config is None:
            return
        for callback in callbacks:
            try:
                callback(config)
            except Exception:
                # Log but don't crash
                logging.getLogger(__name__).exception("Config callback error")

    def start_watching(self) -> None:
        """Start watching config file for changes."""
        if self._watch_thread and self._watch_thread.is_alive():
            return

        self._stop_watch.clear()
        self._watch_thread = threading.Thread(target=self._watch_loop, daemon=True)
        self._watch_thread.start()

    def stop_watching(self) -> None:
        """Stop watching config file."""
        self._stop_watch.set()
        if self._watch_thread:
            self._watch_thread.join(timeout=5)

    def _digest(self) -> str | None:
        """Digest of the config file as it is on disk, or None if it cannot be read."""
        try:
            return hashlib.sha256(self.config_path.read_bytes()).hexdigest()
        except OSError:
            return None

    def _handle_observed_change(self) -> None:
        """Reload and notify after a change on disk, skipping this process's own save.

        ``_write`` replaces the file atomically and has already notified the callbacks,
        so a watcher event caused by that save must neither reload — it would swap the
        freshly validated config for a re-read copy — nor notify a second time.
        """
        if self._digest() == self._last_written_digest:
            logger.debug("Config file change is this process's own save, already notified")
            return
        self.load()
        self._notify_callbacks()

    def _watch_loop(self) -> None:
        """Watch loop for config file changes."""
        try:
            for changes in watch(str(self.config_path), stop_event=self._stop_watch):
                for change_type, path in changes:
                    if change_type in (Change.modified, Change.added):
                        logger.info("Config file changed: %s", path)
                        try:
                            self._handle_observed_change()
                        except Exception:
                            logger.exception("Failed to reload config")
        except Exception:
            logger.exception("Config watch error")


# Global config manager instance
_config_manager: ConfigManager | None = None


def get_config_manager(config_path: str | Path | None = None) -> ConfigManager:
    """Get global config manager instance."""
    global _config_manager  # noqa: PLW0603
    if _config_manager is None:
        path = config_path or "config/config.yaml"
        _config_manager = ConfigManager(path)
    elif config_path:
        # The singleton already exists; silently ignoring an explicit path
        # leaves callers with a different config than they requested.
        wanted = Path(config_path).resolve()
        current = Path(_config_manager.config_path).resolve()
        if wanted != current:
            logging.getLogger(__name__).warning(
                "Ignoring config path %s: singleton already loaded %s",
                config_path,
                _config_manager.config_path,
            )
    return _config_manager


def get_config(config_path: str | Path | None = None) -> Config:
    """Get current configuration."""
    return get_config_manager(config_path).config
