# Complete Configuration Reference — ride-the-api

> YAML configuration file (default: `config/config.yaml`).  
> All values shown are the **defaults** applied by the Pydantic `Config` model.

---

## Index

1. [core](#core) — Database and context
2. [proxy](#proxy) — HTTP proxy, TLS and fallback
3. [security](#security) — Control-plane authentication
4. [vendors](#vendors) — IoT vendor configuration
5. [models](#models) — ML models and inference
6. [control](#control) — Control, policy and online learning
7. [observability](#observability) — Logging, metrics, tracing and health check
8. [dns](#dns) — DNS integration (a DNS filter, the DNS filter)
9. [traffic_selection](#traffic_selection) — Traffic selection rules
10. [llm_decipher](#llm_decipher) — LLM-based deciphering
11. [modification](#modification) — Request/response modification rules
12. [correlation](#correlation) — Request-response correlation
13. [learning](#learning) — Learning and production modes
14. [tls_decrypt](#tls_decrypt) — TLS decryption/MITM
15. [protocol_servers](#protocol_servers) — Multi-protocol servers
16. [connection_watchdog](#connection_watchdog) — Auto-heal of a wedged process

---

## core

Database and per-device context configuration.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `database_url` | `string` | `"sqlite+aiosqlite:///./ridebase/core.db"` | Core database connection URL (SQLite with aiosqlite) |
| `device_db_dir` | `string` | `"./ridebase/devices"` | Directory for per-device databases |
| `device_databases` | `dict[string, string]` | `{}` | Device-name → database path map, to override the default path |
| `ip_profiles` | `dict[string, object]` | `{}` | Per-IP overrides: `database` (custom DB URL), `connection` (`auto` default \| `tls` \| `http` \| `mqtt` \| `coap` \| `modbus`) and `bypass` (boolean, default `false`) |
| `default_context_buffer_size` | `integer` | `524288` | Default context buffer size in bytes (default 512 KB). Possible values from enum `ContextBufferSizes`: `131072` (128 KB), `262144` (256 KB), `524288` (512 KB), `1048576` (1 MB), `2097152` (2 MB), `5242880` (5 MB), `10485760` (10 MB) |

`ip_profiles` — the `bypass` flag forwards that IP source's traffic straight to
the real cloud **without analysis** (no buffer/LLM/local match). It can be set
here or toggled from the dashboard "Bypass" switch, which persists back to this
file. Default is `false`.

Example:

```yaml
core:
  database_url: "sqlite+aiosqlite:///./ridebase/core.db"
  device_db_dir: "./ridebase/devices"
  device_databases:
    termostato_soggiorno: "./ridebase/custom/termostato.db"
  ip_profiles:
    "192.168.1.60":
      connection: http
      bypass: true
  default_context_buffer_size: 1048576
```

---

  ## buffer

  Transient capture buffer storage backend, independently configurable for each device.

  | Field | Type | Default | Description |
  |-------|------|---------|-------------|
  | `backend` | `string` | `"disk"` | Where the raw capture buffer lives until it is flushed to the LLM. `disk` (alias `sqlite`) is the **SQLite backend**: pairs go to the durable per-device database and survive a restart. `memory` (alias `ram`) keeps them in a process-shared in-memory SQLite engine, which is faster and gone with the process. Can be switched at runtime from the dashboard toggle or `PUT /api/settings/buffer-backend`, and the switch carries the pairs in flight. An unknown name is a configuration error, not a silent fallback |

  Example:

  ```yaml
  buffer:
    backend: "disk"  # "disk" (SQLite, survives a restart) | "memory" (RAM, volatile)
  ```

  Notes:

  - In `memory` mode the buffered pairs are **volatile** — they are lost on process restart. Already-learned patterns and durable stats remain on disk.
- The block lives at the **top level** of `config.yaml` (`buffer:`, not nested under `core:`). A file that still nests it under `core:` is accepted for compatibility, and the top-level block wins when both are present — a silently ignored nested block is exactly how a chosen backend used to have no effect.
- In `memory` mode every session of the process shares one in-memory connection, so sessions are serialized: one holds the connection (and its transaction) for its whole lifetime. This is deliberate — two overlapping sessions on that connection would otherwise commit or roll back each other's half-done work.
  - Both `BufferManager` (export/import) and `ContextBuffer` (learning pipeline) share the same in-process RAM buffer, so exports still see buffered pairs while RAM mode is active.
  - RAM mode is process-local: the buffer is not shared between separate processes (e.g. multiple replicas).

  ---

  ## proxy

Main HTTP proxy configuration, listening TLS and fallback behavior.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `host` | `string` | `"0.0.0.0"` | Address the proxy listens on |
| `port` | `integer` | `8911` | Main proxy port |
| `tls` | `TLSConfig` | — | Proxy TLS configuration |
| `request_timeout` | `integer` | `30` | Request handling timeout in seconds |
| `max_request_size` | `integer` | `1048576` | Maximum control-plane (`/api/*`) request size in bytes (1 MB). The sniffer capture import (`POST /api/devices/{id}/sniffer/import`) is **exempt** and uses `max_device_request_size` instead, because HAR/PCAP files are routinely larger. `0` = no cap |
| `max_device_request_size` | `integer` | `16777216` | Maximum device request size through the proxy, **and** the cap for capture uploads, in bytes (16 MB; `0` = no cap) |
| `fallback` | `FallbackConfig` | — | Vendor cloud fallback configuration |

### proxy.tls

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `true` | Enable TLS on the inbound proxy |
| `cert_file` | `string` | `"./certs/ride-api.pem"` | Path to the proxy TLS certificate |
| `key_file` | `string` | `"./certs/ride-api.key"` | Path to the proxy TLS private key |

### proxy.fallback

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `true` | Enable automatic fallback to vendor cloud |
| `timeout` | `integer` | `10` | Fallback timeout in seconds |
| `retry_count` | `integer` | `2` | Number of fallback retries |
| `confidence_threshold` | `float` | `0.7` | Confidence threshold below which fallback is triggered (0.0 – 1.0) |

Example:

```yaml
proxy:
  host: "0.0.0.0"
  port: 8911
  tls:
    enabled: true
    cert_file: "./certs/ride-api.pem"
    key_file: "./certs/ride-api.key"
  request_timeout: 30
  max_request_size: 1048576
  max_device_request_size: 16777216
  fallback:
    enabled: true
    timeout: 10
    retry_count: 2
    confidence_threshold: 0.7
```

---

## security

Control-plane authentication. The FastAPI server doubles as the administrative
control plane (`/api/*`). When `auth_enabled` is true (default), every `/api/*`
route requires a **single password** that grants full access (reads and
writes) — there is no read-only vs admin distinction.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `auth_enabled` | `boolean` | `true` | Require the password for every `/api/*` route |
| `password` | `string` | `""` | The control-plane password. Sent via the `X-API-Key` header or `Authorization: Bearer <password>` |

> **Empty password:** if `auth_enabled` is true but `password` is empty, the
> control plane is **locked** — every `/api/*` request is rejected with `503`
> and the header `X-Auth-Setup: required`. On a fresh install the UI shows the
> "Imposta la password di controllo" dialog, which calls `POST
> /api/auth/password` (only route reachable without credentials while the
> password is empty) so you can set it from the browser. Alternatively set
> `security.password` in `config.yaml` and restart. No keys are generated
> automatically.

```yaml
security:
  auth_enabled: true
  password: "your-password-here"
```

---

## vendors

Configuration for each supported IoT vendor. It is a key-value dictionary where the key is the vendor name (e.g. `"shelly"`, `"mqtt"`, `"coap"`).

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `true` | Enable the vendor |
| `cloud` | `CloudConfig` | — | Vendor cloud endpoint |
| `adapter` | `AdapterConfig` | — | Python adapter to load for the vendor |

### vendors.\<vendor\>.cloud

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `api_endpoint` | `string` | `""` | Vendor cloud REST API endpoint |
| `mqtt_endpoint` | `string` | `""` | Vendor cloud MQTT endpoint |
| `mqtt_port` | `integer` | `8883` | Vendor cloud MQTT port |

### vendors.\<vendor\>.adapter

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `class` | `string` | `""` | Fully qualified adapter class name (e.g. `"adapters.shelly.ShellyAdapter"`) |
| `extra` | `dict` | `{}` | Vendor-specific extra configuration (passed to the adapter) |

Example:

```yaml
vendors:
  shelly:
    enabled: true
    cloud:
      api_endpoint: "https://api.shelly.cloud"
      mqtt_endpoint: "mqtt.shelly.cloud"
      mqtt_port: 8883
    adapter:
      class: "adapters.shelly.ShellyAdapter"
      extra:
        auth_token: "..."
  mqtt:
    enabled: true
    adapter:
      class: "adapters.mqtt.MQTTAdapter"
```

---

## models

ML model (ONNX) configuration for local inference.

> **Note:** the ONNX runtime itself (`onnxruntime`) is **optional** — install it
> with the `inference` extra (`pip install -e ".[inference]"`). The base install
> does not ship it, and most setups (LLM via API cloud, e.g. a a proxy host)
> do not serve local models.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `registry_path` | `string` | `"models"` | Directory containing registered ONNX models |
| `defaults` | `ModelDefaults` | — | Default models for each device type |
| `inference` | `InferenceConfig` | — | ONNX inference runtime configuration |
| `hot_reload` | `HotReloadConfig` | — | Model hot-reloading |

### models.defaults

Device-name → ONNX model filename dictionary.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `ac` | `string` | `"example_ac_v1.onnx"` | Default model for air conditioners |
| `heat_pump` | `string` | `"example_hp_v1.onnx"` | Default model for heat pumps |

### models.inference

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `batch_size` | `integer` | `1` | Batch size for inference |
| `intra_op_threads` | `integer` | `2` | ONNX Runtime intra-operation threads |
| `inter_op_threads` | `integer` | `2` | ONNX Runtime inter-operation threads |
| `execution_providers` | `array[string]` | `["CPUExecutionProvider"]` | ONNX execution providers (e.g. `CPUExecutionProvider`, `CUDAExecutionProvider`) |

### models.hot_reload

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `true` | Enable hot-reloading of models |
| `check_interval` | `integer` | `30` | Interval in seconds between update checks |

Example:

```yaml
models:
  registry_path: "models"
  defaults:
    ac: "example_ac_v1.onnx"
    heat_pump: "example_hp_v1.onnx"
  inference:
    batch_size: 1
    intra_op_threads: 2
    inter_op_threads: 2
    execution_providers:
      - "CPUExecutionProvider"
  hot_reload:
    enabled: true
    check_interval: 30
```

---

## control

Control system configuration: active policy and online learning.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `policy` | `PolicyConfig` | — | Control policy configuration |
| `online_learning` | `OnlineLearningConfig` | — | Online pattern learning |

### control.policy

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `evaluation_interval` | `integer` | `60` | Interval in seconds between policy evaluations |
| `default_policy` | `string` | `"pid_thermal"` | Default policy name (e.g. `pid_thermal`, `rule_based`) |

### control.online_learning

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `true` | Enable online learning |
| `buffer_size` | `integer` | `1000` | Maximum sample buffer size before update |
| `update_interval` | `integer` | `3600` | Interval in seconds between model updates (1 hour) |
| `min_samples_for_update` | `integer` | `100` | Minimum number of samples required to start an update |

Example:

```yaml
control:
  policy:
    evaluation_interval: 60
    default_policy: "pid_thermal"
  online_learning:
    enabled: true
    buffer_size: 1000
    update_interval: 3600
    min_samples_for_update: 100
```

---

## observability

System observability: structured logging, Prometheus metrics, distributed tracing and health check.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `logging` | `LoggingConfig` | — | Logging configuration |
| `metrics` | `MetricsConfig` | — | Prometheus metrics exposure |
| `tracing` | `TracingConfig` | — | Distributed tracing (OpenTelemetry) |
| `health_check` | `HealthCheckConfig` | — | HTTP health check endpoint |

### observability.logging

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `level` | `string` | `"INFO"` | Log level, **case-insensitive** (`debug` == `DEBUG`); a numeric level is accepted as well. An unknown name falls back to `INFO` with a warning instead of stopping the service |
| `format` | `string` | `"json"` | Log format (`json`, `text`) |
| `output` | `string` | `"stdout"` | Log destination: `stdout`, `stderr`, or a file path (missing parent directories are created). An unusable path falls back to `stderr` with a warning |

Logs are emitted through a [`structlog`](https://github.com/hynek/structlog) pipeline
configured in `core/logging_config.py` (native `python` logger integration + JSON or text
formatter), replacing a bare `logging.basicConfig`.

### observability.metrics

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `true` | Enable Prometheus metrics exposure |
| `port` | `integer` | `9090` | Metrics server port |
| `path` | `string` | `"/metrics"` | Metrics endpoint path |

When `enabled`, a small HTTP server is started on its **own port** (default
`9090`, separate from the proxy's `8911`) serving the configured path in
Prometheus text exposition format. It exposes the custom `ride_api_*` metrics
listed in `api.md` (requests/local-hits/cloud-misses counters, device-count and
buffer-size gauges) plus the standard `python_*` runtime metrics. The gauges are
refreshed every few seconds from live state. `ride_api_buffer_size_bytes` is
the actual pending (unflushed) occupancy of the capture buffer across all
devices — it grows as pairs are captured and drops when they are flushed or
deleted — not the configured `context_buffer_size` capacity. When `enabled` is
`false`, the server is not started (the port stays closed).

### observability.tracing

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `true` | Enable distributed tracing |
| `exporter` | `string` | `"console"` | Tracing exporter (`console`, `otlp`) |
| `otlp_endpoint` | `string` | `"http://localhost:4317"` | OTLP gRPC endpoint for trace export |
| `sample_rate` | `float` | `0.1` | Trace sampling rate (0.0 – 1.0) |

When `enabled`, an OpenTelemetry `TracerProvider` is configured with the chosen
exporter and a single-span, per-proxy-request trace is emitted (span
`proxy.handle_request` with vendor/method/path/device-id/action attributes).
`exporter=console` works out of the box. `exporter=otlp` requires the optional
`[otlp]` extra (`opentelemetry-exporter-otlp-proto-grpc`); if that package is
missing the exporter falls back to `console` and logs a warning. `sample_rate`
sets the probability that a new trace is sampled (0.0 – 1.0).

### observability.health_check

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `true` | Enable health check endpoint |
| `port` | `integer` | `8080` | Health check server port |
| `path` | `string` | `"/health"` | Health check endpoint path |

Example:

```yaml
observability:
  logging:
    level: "INFO"
    format: "json"
    output: "stdout"
  metrics:
    enabled: true
    port: 9090
    path: "/metrics"
  tracing:
    enabled: true
    exporter: "console"
    otlp_endpoint: "http://localhost:4317"
    sample_rate: 0.1
  health_check:
    enabled: true
    port: 8080
    path: "/health"
```

---

## dns

DNS integration for local resolution and rewriting.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `dnsfilter_custom_dns` | `string` | `""` | a DNS filter API URL for custom DNS (empty = disabled) |
| `adguard_rewrites` | `string` | `""` | the DNS filter API URL for DNS rewrites (empty = disabled) |
| `enabled` | `boolean` | `false` | run the DNS interception server (port 53 needs `CAP_NET_BIND_SERVICE` or root) |
| `listen_host` / `listen_port` | `string` / `integer` | `"0.0.0.0"` / `53` | where the DNS server listens |
| `answer_ip` | `string` | `""` | address returned for intercepted names; empty = detect the LAN address |
| `answer_ttl` | `integer` | `60` | TTL of the synthesised answers |
| `forward_timeout` | `float` | `5.0` | per-upstream timeout, seconds |
| `dns_servers` / `dns_servers_v6` | `array[string]` | `8.8.8.8`, `1.1.1.1` / Google and Cloudflare v6 | upstream resolvers, tried in order. One that points at this server on its own listening port is skipped (it would be a resolution loop), and a warning is logged once |
| `intercept` | `array[string]` | `[]` | names answered with this proxy's address: exact names or `*.domain` wildcards |
| `intercept_all` | `boolean` | `false` | answer **every** name with this proxy's address |
| `exclude` | `array[string]` | `ntp.*`, `time.*`, `ocsp.*`, `crl.*`, `*.local`, `*.lan`, `*.localdomain` | names that are **never** intercepted and always forwarded |

Example:

```yaml
dns:
  dnsfilter_custom_dns: "http://192.168.1.100/admin/api.php"
  adguard_rewrites: "http://192.168.1.101:80/control/rewrite"
  enabled: true
  intercept:
    - "ats.iot.vendor-cloud.example"
  intercept_all: false
  exclude:
    - "ntp.*"
    - "*.local"
```

### Intercepting every name (and why the exclusions matter)

Listing domains one by one only works for the devices you already know about. With
`intercept_all: true` every device that uses this host as its DNS resolver reaches the
proxy, whether or not its domain was ever listed — which is what actually fills the
capture buffer.

The proxy never applies `intercept_all` to its **own** queries (a client that is this machine,
loopback or one of its own interface addresses):
answering its own resolution with its own address would be a resolution loop, not a
capture. A name listed in `intercept` is still honoured for a local query, so a
`dig` from the box itself shows the real policy, and the proxy's own queries are
never recorded in the discovery log — the log is about devices.

Precedence, highest first: **an exclusion you wrote > adapter claim > the shipped default
exclusions > `intercept` > `intercept_all`**.

- An exclusion **you** write always wins: over `intercept`, over `intercept_all` and even
  over a name a registered adapter claims. A rule typed by hand must mean what it says,
  never be overridden silently.
- The exclusions **shipped by default** (`ntp.*`, `time.*`, `ocsp.*`, `crl.*`, `*.local`,
  `*.lan`, `*.localdomain`) are soft: they yield to a name an adapter explicitly claims, so
  shipping an adapter is still enough to make its service interceptable — `shelly-*.local`
  lives inside the default `*.local`.
- The list cannot record where a value came from, so retyping `*.local` by hand does not
  harden it. To keep one adapter-claimed family out, exclude that family
  (`shelly-*.local`), not the default pattern it falls inside.

The defaults keep clock (NTP),
certificate (OCSP/CRL) and local names out of the proxy: hijacking those breaks
devices without teaching the proxy anything. Devices that pin their vendor
certificate still refuse our certificate, so their traffic is relayed undecrypted —
they show up as contacts, not as buffered request/response pairs.

### Discovery: which domains *should* be intercepted

Every query answered on the DNS port is recorded (one row per device + name, with a
hit counter) in the core DB table `dns_query_log`, batched — never on the query path.
The dashboard panel **DNS Discovery** lists what each device asked for, marks each
name as `intercepted`, `excluded` or `forwarded`, and promotes a discovered name to
the intercept list with one click (persisted to `dns.intercept`, applied without a
restart).

```http
GET    /api/dns/discovery              # what devices asked for, with its current state
POST   /api/dns/intercept              # {"hostname": "*.iot.vendor.example"}
DELETE /api/dns/intercept/{hostname}
GET    /api/dns/settings
PUT    /api/dns/settings               # {"intercept_all": true, "exclude": [...]}
DELETE /api/dns/discovery              # clear the log
```

---

## traffic_selection

Rules for selecting which traffic to intercept, forward, or block.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `default_action` | `string` | `"intercept"` | Default action for traffic not covered by rules (`intercept`, `forward`, `block`) |
| `rules` | `array[TrafficRule]` | `[]` | List of traffic selection rules |

### traffic_selection.rules[]

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `name` | `string` | `""` | Descriptive rule name |
| `scope` | `string` | `"local"` | Rule scope (`local`, `cloud`) |
| `match_type` | `string` | `"cidr"` | Match type (`cidr`, `hostname`, `port`) |
| `match_value` | `string` | `""` | Value to match (e.g. CIDR, hostname, port) |
| `action` | `string` | `"intercept"` | Action to apply (`intercept`, `forward`, `block`) |
| `priority` | `integer` | `0` | Rule priority (higher values take precedence) |
| `enabled` | `boolean` | `true` | Enable/disable the rule |

Example:

```yaml
traffic_selection:
  default_action: "intercept"
  rules:
    - name: "Shelly cloud traffic"
      scope: "cloud"
      match_type: "hostname"
      match_value: "*.shelly.cloud"
      action: "intercept"
      priority: 10
      enabled: true
    - name: "Trusted local traffic"
      scope: "local"
      match_type: "cidr"
      match_value: "10.0.0.0/8"
      action: "forward"
      priority: 5
      enabled: true
```

---

## llm_decipher

Deciphering unknown protocols or encrypted payloads via Large Language Model.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `true` | Enable LLM-based deciphering |
| `default_profile` | `string` | `"default"` | Default LLM profile name |
| `profiles` | `dict[string, LLMDecipherProfile]` | `{}` | Configurable LLM profiles (key = profile name) |

### llm_decipher.profiles.\<name\>

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `base_url` | `string` | `""` | LLM API base URL (e.g. `https://api.openai.com/v1`) |
| `api_key` | `string` | `""` | API key for LLM access |
| `model_id` | `string` | `""` | LLM model identifier (e.g. `gpt-4o`, `claude-3`) |
| `prompt_template` | `string` | `""` | Prompt template to guide deciphering |
| `max_tokens` | `integer` | `2048` | Ceiling on the tokens one completion may generate; `0` sends no parameter |
| `enabled` | `boolean` | `true` | Enable this profile |
| `timeout` | `integer` | `30` | Per-request timeout in seconds |
| `max_retries` | `integer` | `2` | Retries **after** the first attempt, for transient failures only (408/409/429 and any 5xx); other 4xx are answered the same way on every attempt, so they are not retried. The OpenAI SDK's own retries are disabled, so one call issues at most `max_retries + 1` POSTs |

A completion without a ceiling is a trap with a local model: one that does not honour the
requested JSON format keeps generating until the context or the client `timeout` stops it,
and the retryer then pays that timeout again. The call cannot yield anything useful either
way — with `max_tokens` it fails fast and visibly instead of costing a minute per attempt.

API keys are typed as [`pydantic`](https://docs.pydantic.dev/) `SecretStr` (via the
`pydantic-settings` / pydantic field validators), so credentials never appear in logs, error
messages, or serialized state.

Example:

```yaml
llm_decipher:
  enabled: true
  default_profile: "default"
  profiles:
    default:
      base_url: "https://api.openai.com/v1"
      api_key: "${OPENAI_API_KEY}"
      model_id: "gpt-4o"
      max_tokens: 2048
      prompt_template: "Decode the following IoT payload into JSON format:\n{payload}"
```

---

## modification

Rules to modify, block, inject, replace, redirect, or delay requests/responses.

Available actions (enum `ModificationAction`):

| Action | Description |
|--------|-------------|
| `modify` | Modify the target field value |
| `block` | Block the request/response |
| `inject` | Inject a new field or payload |
| `replace` | Completely replace the payload |
| `redirect` | Redirect the request to another endpoint |
| `delay` | Delay request processing |

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `true` | Enable the modification system |
| `rules` | `array[ModificationRule]` | `[]` | List of modification rules |

### modification.rules[]

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `name` | `string` | `""` | Descriptive rule name |
| `scope` | `string` | `"local"` | Rule scope (`local`, `cloud`) |
| `match_type` | `string` | `"hostname"` | Legacy match type (`hostname`, `path`, `header`, `payload`) |
| `match_value` | `string` | `""` | Legacy value to match |
| `action` | `string` | `"modify"` | Action to perform (`modify`, `block`, `inject`, `replace`, `redirect`, `delay`) |
| `target_field` | `string` | `""` | Legacy payload field to apply the action on |
| `target_value` | `string` | `""` | Legacy value to set for the target field |
| `direction` | `string` | `"request"` | Apply direction (`request`, `response`, `both`) |
| `priority` | `integer` | `0` | Rule priority (higher values take precedence) |
| `enabled` | `boolean` | `true` | Enable/disable the rule |

The engine also accepts the native field set, which lets a rule narrow
matching precisely instead of relying on the legacy `match_type`/`match_value`:

| Field | Type | Description |
|-------|------|-------------|
| `match_vendor` | `string` | Restrict to a device vendor (e.g. `shelly`) |
| `match_device_type` | `string` | Restrict to a device type (e.g. `plug`) |
| `match_intent` | `string` | Restrict to a deciphered intent (e.g. `turn_on`) |
| `match_field_path` | `string` | JSONPath of the field to match on |
| `match_headers` | `object` | Header name → expected value map |
| `match_method` | `string` | HTTP method to match (e.g. `POST`) |
| `match_path_pattern` | `string` | Regex for the request path |
| `action_params` | `object` | Per-action parameters (`operation`, `value`, `field_path`, `body`, `path`, `delay_ms`, ...) |

Legacy `match_type`/`match_value` rules are translated to the native format at
load time (header-hostname matches become `match_headers`/host, and
`target_field`/`target_value` map onto `action_params`), so existing configs
keep working.

Example:

```yaml
modification:
  enabled: true
  rules:
    - name: "Override temperature"
      scope: "local"
      match_type: "hostname"
      match_value: "living-room-thermostat"
      action: "modify"
      target_field: "target_temp"
      target_value: "22.0"
      priority: 10
      enabled: true
    - name: "Block dangerous command"
      scope: "local"
      match_type: "path"
      match_value: "/cmd/reboot"
      action: "block"
      priority: 100
      enabled: true
```

---

## correlation

Correlation between requests and responses to reconstruct device-cloud dialog.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `true` | Enable request-response correlation |
| `http` | `CorrelationHTTPConfig` | — | Correlation configuration for HTTP |
| `mqtt` | `CorrelationMQTTConfig` | — | Correlation configuration for MQTT |
| `coap` | `CorrelationCoAPConfig` | — | Correlation configuration for CoAP |
| `store_pairs` | `boolean` | `true` | Enable persistence of correlated pairs to database |
| `max_pairs_per_device` | `integer` | `10000` | Maximum number of pairs kept per device |
| `pair_ttl_hours` | `integer` | `168` | Pair time-to-live in hours (default 7 days) |

### correlation.http

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `method` | `string` | `"connection"` | Correlation method (`connection`, `header`) |
| `correlation_header` | `string` | `"X-Request-ID"` | Name of the header used for correlation |
| `keep_alive_timeout` | `integer` | `30` | Keep-alive timeout in seconds for connection-based correlation |

### correlation.mqtt

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `method` | `string` | `"topic_sequence"` | Correlation method (`topic_sequence`, `packet_id`) |
| `qos_tracking` | `boolean` | `true` | Track MQTT packet QoS for correlation |
| `retain_handling` | `string` | `"include"` | Retained message handling (`include`, `exclude`) |

### correlation.coap

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `method` | `string` | `"message_id"` | Correlation method (`message_id`, `token`) |
| `confirmable_timeout` | `integer` | `5` | Timeout in seconds for CoAP confirmable messages |

Example:

```yaml
correlation:
  enabled: true
  http:
    method: "connection"
    correlation_header: "X-Request-ID"
    keep_alive_timeout: 30
  mqtt:
    method: "topic_sequence"
    qos_tracking: true
    retain_handling: "include"
  coap:
    method: "message_id"
    confirmable_timeout: 5
  store_pairs: true
  max_pairs_per_device: 10000
  pair_ttl_hours: 168
```

---

## learning

Learning modes and thresholds for automatic transition from learning to production.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `true` | Enable the learning system |
| `default_mode` | `string` | `"learning"` | Default operating mode: `learning` (learns), `production` (serves local responses), `hybrid` (mixed) |
| `default_match_threshold` | `float` | `0.85` | Default similarity threshold to consider a pattern matching (0.0 – 1.0) |
| `auto_switch_to_production` | `boolean` | `false` | Automatically switch to production mode when requirements are met |
| `min_patterns_for_production` | `integer` | `10` | Minimum number of patterns required to enter production mode |
| `min_match_rate_for_production` | `float` | `80.0` | Minimum match rate percentage required to enter production (0.0 – 100.0) |
| `production_no_fallback` | `boolean` | `false` | If `true`, in production mode requests with no local response return an error instead of falling back to the cloud |
| `signal_forward_to_cloud` | `boolean` | `false` | If `true`, requests with no response in production/hybrid mode return an `X-Action: forward` header instead of calling `adapter.forward_to_cloud()` internally. Intended for deployments behind a reverse proxy |

How the automatic transition decides:

- **Rolling window, not lifetime**: the match rate used for promotion and rollback is computed over the
  device's rolling window of recent results (`recent_results`, up to 1000 samples, errors excluded).
  A device that has finished learning climbs toward 100% as its recent requests become hits, instead of
  being held back by early misses; a device freshly promoted is judged on its production traffic.
- **Sample floor**: at least 50 hit/miss samples must be in the window for a decision to be taken.
- **Promotion is opt-in**: the scheduler promotes a device only when `auto_switch_to_production` is `true`.
  With it off, the mode changes only by hand.
- **Rollback respects manual control**: in production a rate below `ROLLBACK_MATCH_RATE` (90%) reverts the
  device to learning, but only while the device's `auto_switch_enabled` flag is on — a device promoted or
  pinned by hand is never pulled back automatically.
- **Mode changes reset the counters**: switching a device's mode zeroes its match counters (patterns,
  templates and buffered flushes are kept), so the new mode is measured on its own traffic.
- **Learning measures what it would serve**: in learning the request is still forwarded and captured, but
  the engine also evaluates it against the learned patterns (a *shadow match*), so the match rate reflects
  the share of traffic the patterns already cover.

Example:

```yaml
learning:
  enabled: true
  default_mode: "learning"
  default_match_threshold: 0.85
  auto_switch_to_production: false
  min_patterns_for_production: 10
  min_match_rate_for_production: 80.0
  production_no_fallback: false
  signal_forward_to_cloud: false
```

---

## tls_decrypt

TLS decryption (MITM) to intercept encrypted traffic.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `false` | Enable TLS decryption (disabled by default) |
| `listen_ports` | `array[integer]` | `[443, 8443]` | HTTPS interception ports. This MITM decodes HTTP/1.1 over TLS; MQTT-TLS, DTLS, and other binary protocols need protocol-specific handlers. **Read-only at runtime**: configured only here, never added/removed via the API |
| `ca_cert_path` | `string` | `"./certs/ca.pem"` | Path to the CA certificate used to sign MITM certificates |
| `ca_key_path` | `string` | `"./certs/ca.key"` | Path to the CA private key |
| `device_certs_dir` | `string` | `"./data/device_certs"` | Directory for per-device generated certificates |
| `external_certs_dir` | `string` | `"./data/external_certs"` | Directory for imported external certificates |
| `pinning_bypass` | `dict[string, PinningBypassConfig]` | `{}` | Per-vendor operator guidance only; Ride-the-API does not apply a client-side pinning bypass. A client that rejects the proxy certificate is relayed as encrypted TLS and contributes no HTTP pair to the LLM buffer. |
| `min_tls_version` | `string` | `"TLSv1.2"` | Minimum TLS version accepted by the intercepted TLS server |
| `max_tls_version` | `string` | `"TLSv1.3"` | Maximum TLS version accepted by the intercepted TLS server. Both settings accept `TLSv1.0` through `TLSv1.3`; the minimum must not exceed the maximum. |

### tls_decrypt.pinning_bypass.\<vendor\>

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `strategy` | `string` | `"mitm_proxy"` | Manual handling note: `mitm_proxy` requires the device to trust the Ride-the-API CA; `frida` requires the operator to run the script on the device; `disable_pin_check` requires a device-side change. Saving a value does not change TLS behavior. |

A TLS client that rejects the generated certificate is automatically relayed without
decryption so its cloud connection can continue. In that state the proxy cannot parse
HTTP, correlate request/response pairs, or buffer them for the LLM. Install and trust
the Ride-the-API CA on the device, or manually instrument a supported app with the
script at `/api/tls/frida/script.js` (an authenticated API route; send `X-API-Key`); the server does not run Frida or alter the app.

Example:

```yaml
tls_decrypt:
  enabled: false
  listen_ports:
    - 443
    - 8443
  ca_cert_path: "./certs/ca.pem"
  ca_key_path: "./certs/ca.key"
  device_certs_dir: "./data/device_certs"
  external_certs_dir: "./data/external_certs"
  pinning_bypass:
    shelly:
      strategy: "mitm_proxy"
    nest:
      strategy: "frida"
  min_tls_version: "TLSv1.2"
  max_tls_version: "TLSv1.3"
```

---

## protocol_servers

Servers for additional protocols beyond HTTP. The non-TLS servers below
(MQTT, CoAP, Modbus, WebSocket, Raw TCP) listen **by default** so that any
device redirected onto one of their ports is recognized automatically. Bridges
and HTTP/2 stay disabled (HTTP/2's default port 443 collides with the TLS MITM).

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `mqtt` | `MQTTServerConfig` | — | MQTT broker/server |
| `coap` | `CoAPServerConfig` | — | CoAP server |
| `modbus` | `ModbusServerConfig` | — | Modbus TCP server |
| `websocket` | `WebSocketServerConfig` | — | WebSocket server |
| `raw_tcp` | `RawTCPServerConfig` | — | Raw TCP server |
| `http2` | `HTTP2ServerConfig` | — | HTTP/2 server (h2/h2c) |
| `zigbee_bridge` | `ZigbeeBridgeConfig` | — | Zigbee bridge (Zigbee2MQTT) |
| `zwave_bridge` | `ZWaveBridgeConfig` | — | Z-Wave bridge (Z-Wave JS UI) |
| `matter_bridge` | `MatterBridgeConfig` | — | Matter bridge (Matter.js) |

---

### protocol_servers.mqtt

Embedded MQTT broker server.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `true` | Enable the MQTT server |
| `host` | `string` | `"0.0.0.0"` | Listen address |
| `port` | `integer` | `1883` | Unencrypted MQTT port |
| `port_tls` | `integer` | `8883` | MQTT TLS port |
| `tls_enabled` | `boolean` | `false` | Enable TLS for MQTT |
| `max_packet_size` | `integer` | `268435` | Maximum MQTT packet size in bytes (256 KB) |
| `topic_filters` | `array[string]` | `["#"]` | MQTT topic filters to intercept (all by default) |

---

### protocol_servers.coap

CoAP (Constrained Application Protocol) server.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `true` | Enable the CoAP server |
| `host` | `string` | `"0.0.0.0"` | Listen address |
| `port` | `integer` | `5683` | Unencrypted CoAP port |
| `dtls_enabled` | `boolean` | `false` | Enable DTLS for CoAP |
| `dtls_port` | `integer` | `5684` | DTLS port |
| `max_pdu_size` | `integer` | `1024` | Maximum CoAP PDU size in bytes |

---

### protocol_servers.modbus

Modbus TCP server.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `true` | Enable the Modbus server |
| `host` | `string` | `"0.0.0.0"` | Listen address |
| `port` | `integer` | `502` | Modbus TCP port |
| `unit_id` | `integer` | `1` | Default Modbus unit ID |
| `tls_enabled` | `boolean` | `false` | Enable Modbus over TLS (Modbus Security) |
| `tls_port` | `integer` | `802` | Modbus Security port |
| `holding_registers` | `dict[string, integer]` | `{}` | Name → address map for default holding registers |
| `coil_registers` | `dict[string, integer]` | `{}` | Name → address map for default coil registers |

---

### protocol_servers.websocket

WebSocket server.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `true` | Enable the WebSocket server |
| `host` | `string` | `"0.0.0.0"` | Listen address |
| `port` | `integer` | `9000` | WebSocket port |
| `path` | `string` | `"/ws"` | WebSocket endpoint path |
| `max_message_size` | `integer` | `1048576` | Maximum WebSocket message size in bytes (1 MB) |

---

### protocol_servers.raw_tcp

Raw TCP server for non-standard protocols.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `true` | Enable the raw TCP server |
| `host` | `string` | `"0.0.0.0"` | Listen address |
| `port` | `integer` | `9100` | Raw TCP port |
| `buffer_size` | `integer` | `4096` | Read buffer size in bytes |
| `idle_timeout` | `integer` | `300` | Idle timeout in seconds (5 minutes) |
| `protocol_detect` | `boolean` | `true` | Attempt automatic protocol detection |

---

### protocol_servers.http2

HTTP/2 server (supports both h2 and h2c).

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `false` | Enable the HTTP/2 server |
| `host` | `string` | `"0.0.0.0"` | Listen address |
| `port` | `integer` | `443` | HTTP/2 with TLS (h2) port |
| `cleartext_port` | `integer` | `8080` | HTTP/2 cleartext (h2c) port |
| `tls_enabled` | `boolean` | `true` | Enable TLS for HTTP/2 |

---

### protocol_servers.zigbee_bridge

Bridge for Zigbee devices via Zigbee2MQTT.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `false` | Enable the Zigbee bridge |
| `mqtt_host` | `string` | `"localhost"` | Zigbee2MQTT MQTT host |
| `mqtt_port` | `integer` | `1883` | Zigbee2MQTT MQTT port |
| `mqtt_user` | `string` | `""` | MQTT user (empty = no authentication) |
| `mqtt_pass` | `string` | `""` | MQTT password |
| `topic_prefix` | `string` | `"zigbee2mqtt"` | Zigbee2MQTT MQTT topic prefix |
| `reconnect_interval` | `integer` | `10` | Reconnection interval in seconds |

---

### protocol_servers.zwave_bridge

Bridge for Z-Wave devices via Z-Wave JS UI.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `false` | Enable the Z-Wave bridge |
| `connection_type` | `string` | `"mqtt"` | Connection type: `mqtt` or `ws` (WebSocket) |
| `host` | `string` | `"localhost"` | Z-Wave JS UI server host |
| `port` | `integer` | `1883` | MQTT port (used if `connection_type: mqtt`) |
| `ws_port` | `integer` | `3000` | WebSocket port (used if `connection_type: ws`) |
| `mqtt_user` | `string` | `""` | MQTT user (empty = no authentication) |
| `mqtt_pass` | `string` | `""` | MQTT password |

---

### protocol_servers.matter_bridge

Bridge for Matter devices via Matter.js.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `false` | Enable the Matter bridge |
| `controller_port` | `integer` | `5540` | Matter.js controller port |
| `fabric_id` | `integer` | `1` | Matter fabric ID |
| `vendor_id` | `integer` | `65521` | Matter vendor ID (0xFFF1 = test/development) |

---

Complete `protocol_servers` example:

```yaml
protocol_servers:
  mqtt:
    enabled: false
    host: "0.0.0.0"
    port: 1883
    port_tls: 8883
    tls_enabled: false
    max_packet_size: 268435
    topic_filters:
      - "#"
  coap:
    enabled: false
    host: "0.0.0.0"
    port: 5683
    dtls_enabled: false
    dtls_port: 5684
    max_pdu_size: 1024
  modbus:
    enabled: false
    host: "0.0.0.0"
    port: 502
    unit_id: 1
    tls_enabled: false
    tls_port: 802
    holding_registers: {}
    coil_registers: {}
  websocket:
    enabled: false
    host: "0.0.0.0"
    port: 9000
    path: "/ws"
    max_message_size: 1048576
  raw_tcp:
    enabled: false
    host: "0.0.0.0"
    port: 9100
    buffer_size: 4096
    idle_timeout: 300
    protocol_detect: true
  http2:
    enabled: false
    host: "0.0.0.0"
    port: 443
    cleartext_port: 8080
    tls_enabled: true
  zigbee_bridge:
    enabled: false
    mqtt_host: "localhost"
    mqtt_port: 1883
    mqtt_user: ""
    mqtt_pass: ""
    topic_prefix: "zigbee2mqtt"
    reconnect_interval: 10
  zwave_bridge:
    enabled: false
    connection_type: "mqtt"
    host: "localhost"
    port: 1883
    ws_port: 3000
    mqtt_user: ""
    mqtt_pass: ""
  matter_bridge:
    enabled: false
    controller_port: 5540
    fabric_id: 1
    vendor_id: 65521
```

---

## Complete example

```yaml
# config/config.yaml — ride-the-api
core:
  database_url: "sqlite+aiosqlite:///./ridebase/core.db"
  device_db_dir: "./ridebase/devices"
  device_databases: {}
  default_context_buffer_size: 524288

proxy:
  host: "0.0.0.0"
  port: 8911
  tls:
    enabled: true
    cert_file: "./certs/ride-api.pem"
    key_file: "./certs/ride-api.key"
  request_timeout: 30
  max_request_size: 1048576
  fallback:
    enabled: true
    timeout: 10
    retry_count: 2
    confidence_threshold: 0.7

vendors: {}

models:
  registry_path: "models"
  defaults:
    ac: "example_ac_v1.onnx"
    heat_pump: "example_hp_v1.onnx"
  inference:
    batch_size: 1
    intra_op_threads: 2
    inter_op_threads: 2
    execution_providers:
      - "CPUExecutionProvider"
  hot_reload:
    enabled: true
    check_interval: 30

control:
  policy:
    evaluation_interval: 60
    default_policy: "pid_thermal"
  online_learning:
    enabled: true
    buffer_size: 1000
    update_interval: 3600
    min_samples_for_update: 100

observability:
  logging:
    level: "INFO"
    format: "json"
    output: "stdout"
  metrics:
    enabled: true
    port: 9090
    path: "/metrics"
  tracing:
    enabled: true
    exporter: "console"
    otlp_endpoint: "http://localhost:4317"
    sample_rate: 0.1
  health_check:
    enabled: true
    port: 8080
    path: "/health"

dns:
  dnsfilter_custom_dns: ""
  adguard_rewrites: ""

traffic_selection:
  default_action: "intercept"
  rules: []

llm_decipher:
  enabled: true
  default_profile: "default"
  profiles: {}

modification:
  enabled: true
  rules: []

correlation:
  enabled: true
  http:
    method: "connection"
    correlation_header: "X-Request-ID"
    keep_alive_timeout: 30
  mqtt:
    method: "topic_sequence"
    qos_tracking: true
    retain_handling: "include"
  coap:
    method: "message_id"
    confirmable_timeout: 5
  store_pairs: true
  max_pairs_per_device: 10000
  pair_ttl_hours: 168

learning:
  enabled: true
  default_mode: "learning"
  default_match_threshold: 0.85
  auto_switch_to_production: false
  min_patterns_for_production: 10
  min_match_rate_for_production: 80.0
  production_no_fallback: false
  signal_forward_to_cloud: false

tls_decrypt:
  enabled: false
  listen_ports:
    - 443
    - 8443
  ca_cert_path: "./certs/ca.pem"
  ca_key_path: "./certs/ca.key"
  device_certs_dir: "./data/device_certs"
  external_certs_dir: "./data/external_certs"
  pinning_bypass: {}
  min_tls_version: "TLSv1.2"
  max_tls_version: "TLSv1.3"

protocol_servers:
  mqtt:
    enabled: false
    host: "0.0.0.0"
    port: 1883
    port_tls: 8883
    tls_enabled: false
    max_packet_size: 268435
    topic_filters: ["#"]
  coap:
    enabled: false
    host: "0.0.0.0"
    port: 5683
    dtls_enabled: false
    dtls_port: 5684
    max_pdu_size: 1024
  modbus:
    enabled: false
    host: "0.0.0.0"
    port: 502
    unit_id: 1
    tls_enabled: false
    tls_port: 802
    holding_registers: {}
    coil_registers: {}
  websocket:
    enabled: false
    host: "0.0.0.0"
    port: 9000
    path: "/ws"
    max_message_size: 1048576
  raw_tcp:
    enabled: false
    host: "0.0.0.0"
    port: 9100
    buffer_size: 4096
    idle_timeout: 300
    protocol_detect: true
  http2:
    enabled: false
    host: "0.0.0.0"
    port: 443
    cleartext_port: 8080
    tls_enabled: true
  zigbee_bridge:
    enabled: false
    mqtt_host: "localhost"
    mqtt_port: 1883
    mqtt_user: ""
    mqtt_pass: ""
    topic_prefix: "zigbee2mqtt"
    reconnect_interval: 10
  zwave_bridge:
    enabled: false
    connection_type: "mqtt"
    host: "localhost"
    port: 1883
    ws_port: 3000
    mqtt_user: ""
    mqtt_pass: ""
  matter_bridge:
    enabled: false
    controller_port: 5540
    fabric_id: 1
    vendor_id: 65521
```

---

## connection_watchdog

Auto-heal for a wedge observed on long-running installs: every **outgoing** HTTP
call fails with `Connection error.` while local listeners keep serving and the
same call succeeds from a shell. Only a process restart clears it. The watchdog
probes an outbound URL with a **fresh** HTTP client every `interval` seconds and,
after `max_failures` consecutive transport/timeout failures, restarts the service
via `restart_command` (then waits `cooldown` seconds before allowing another
restart). Any HTTP response — even a 4xx/3xx — proves the transport path works,
so only transport/timeout errors count as failures.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | `boolean` | `true` | Enable the probe loop and auto-restart |
| `interval` | `integer` | `60` | Seconds between probes |
| `timeout` | `integer` | `10` | Per-probe HTTP timeout in seconds |
| `max_failures` | `integer` | `5` | Consecutive transport failures before restarting |
| `probe_url` | `string` | `"http://api.openai.com/v1/models"` | Outbound URL to probe; point it at an always-reachable (e.g. LAN) endpoint for a fully local check |
| `restart_command` | `string[]` | `["systemctl","--user","restart","ride-the-api"]` | Command used to restart the process; `[]` disables the restart (log only) |
| `cooldown` | `integer` | `600` | Seconds to wait before allowing another restart (avoids a reboot loop) |

```yaml
connection_watchdog:
  enabled: true
  interval: 60
  timeout: 10
  max_failures: 5
  probe_url: "http://api.openai.com/v1/models"
  restart_command: ["systemctl", "--user", "restart", "ride-the-api"]
  cooldown: 600
```

---

> Document automatically generated from the `Config` model in `/config/ride-the-api/core/config.py`.
> Last updated: based on `core/config.py` — all Pydantic classes and their defaults.