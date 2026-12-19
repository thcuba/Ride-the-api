# Architecture of Ride-the-API

> **Architectural Overview** — on-premise cloud proxy substitute that intercepts, learns, and serves
> IoT device protocols locally via LLM analysis.
>
> Document version: 1.0 — based on `core/` and `adapters/` code.

---

## 1. General Architectural Flow

The system is designed as a six-stage pipeline that transforms encrypted IoT traffic into
autonomous local responses. Each request passes through the following stages:

```
┌──────────┐     ┌──────────────────────────────────────────────────────────────────────────────┐
│  IoT     │     │  Ride-the-API Proxy                                                          │
│  Device  │     │                                                                              │
│          │     │  ┌──────────┐    ┌────────────────┐    ┌───────────────────────────┐          │
│  ──TLS───│────▶│  │  TLS MITM │───▶│  Traffic       │───▶│  LearningOrchestrator     │          │
│  HTTPS   │     │  │  Server   │    │  Selector      │    │  (Pipeline)               │          │
│          │     │  │           │    │                │    │                           │          │
│          │     │  │ ● SNI     │    │ ● CIDR match   │    │  ┌─────────────────┐     │          │
│          │     │  │   extract │    │ ● Hostname      │    │  │ BufferManager   │     │          │
│          │     │  │ ● Dynamic │    │   match         │    │  │ (sliding window)│     │          │
│          │     │  │   cert    │    │ ● Vendor match  │    │  └──────┬──────────┘     │          │
│          │     │  │   gen     │    │ ● Device ID     │    │         │               │          │
│          │     │  │ ● Multi-  │    │   match         │    │  ┌──────▼──────────┐     │          │
│          │     │  │   port    │    │ ● Priority-     │    │  │ LLMRouter       │     │          │
│          │     │  │   listen  │    │   based eval    │    │  │ (LLMDecipher-   │     │          │
│          │     │  └──────────┘    └────────┬───────┘    │  │  │ Service)        │     │          │
│          │     │                           │             │  └──────┬──────────┘     │          │
│          │     │              ┌────────────┘             │         │               │          │
│          │     │              ▼                          │  ┌──────▼──────────┐     │          │
│          │     │      Passthrough (forward to cloud)     │  │ DecipherIngest  │     │          │
│          │     │      ──► UpstreamResolver ──► Cloud     │  └──────┬──────────┘     │          │
│          │     │                                           │         │               │          │
│          │     │              INTERCEPT                    │  ┌──────▼──────────┐     │          │
│          │     │      ◄─────────────────────────►          │  │ PatternEngine   │     │          │
│          │     │                                           │  │ (match + build  │     │          │
│          │     │                                           │  │  local resp.)   │     │          │
│          │     │                                           │  └────────┬───────┘     │          │
│          │     │                                           └───────────┼──────────────┘          │
│          │     │                                                       │                        │
│          │     │                                              ┌────────▼────────┐                │
│          │     │                                              │  Response       │                │
│          │     │                                              │  Local  ──► IoT │                │
│          │     │                                              │  Or             │                │
│          │     │                                              │  Forward Cloud  │                │
│          │     │                                              │  (via nginx /   │                │
│          │     │                                              │   UpstreamRes.) │                │
│          │     │                                              └─────────────────┘                │
│          │     └──────────────────────────────────────────────────────────────────────────────┘
│          │
│          ▼
│     Vendor Cloud
│     (learning phase only)
```

---

## 2. Stages in Detail

### 2.1 TLS MITM Server (`core/tls_mitm.py`)

**Role**: TLS termination for all IoT devices, regardless of vendor.

- **Multi-port listening**: listens on configurable ports (default 8443, 9443, 10443, …),
  so that nginx (reverse proxy sidecar) forwards traffic destined for different cloud ports.
- **SNI Extraction**: analyzes the TLS `ClientHello` without completing the handshake to extract
  the target hostname. This enables dynamic generation of the appropriate certificate.
- **CertManager** (`core/cert_manager.py`): automatically generates a root CA (RSA 4096, SHA-256)
  on first startup, and for each new SNI hostname generates a leaf certificate signed by the CA and
  caches it on disk in `./certs/`.
- **Undecryptable devices are relayed, not broken**: a device that pins its vendor's certificate
  refuses any certificate we generate — a TLS alert arrives and the handshake dies right there. That
  refusal is recorded on the device (`extra_attributes.tls_passthrough`, alongside
  `tls_untrusted_reason`), and from the next connection on the MITM stops terminating TLS for it: the
  ClientHello it has already read is replayed to the real host — resolved through
  `dns.dns_servers`, never through the local resolver, which may well be us — and the two streams are
  piped verbatim. The device keeps talking to its cloud while staying identified, which is the point:
  the communication is not stopped at the proxy, it is simply not decrypted. Interceptable devices
  are untouched by this: they are decrypted, learned, and once the local translation is reliable,
  served locally. Every relayed connection is also recorded (`relayed_connections`: which device,
  which host, bytes each way, duration, outcome), because for a device the proxy cannot see inside
  the contact is the only evidence there is; `GET /api/tls/relayed` lists them and each device card
  shows its count. Failed attempts are recorded as well -- an attempt reveals the device just as
  much as a success does.
- **Unpinned Learning via Sniffer Capture**: for devices with strict certificate pinning where live
  TLS interception is impossible, Ride-the-API provides an offline capture ingestion pathway
  (`core/sniffer/`). Traffic captured from companion mobile apps (e.g. via Proxyman/Charles as HAR)
  or network interfaces (e.g. via Wireshark/tcpdump as PCAP/PCAPNG) can be ingested directly into
  the device's buffer to train patterns without decrypting the device's TLS stream live.
- **IP-first device routing**: device identity is determined by the **source IP address**,
  not by port or hostname. A device is registered as soon as it **presents itself**: the callback
  fires the moment the `ClientHello` has been read and its SNI extracted, *before* the handshake is
  attempted, recording the source address in `ip_addresses` and the requested hostnames in
  `extra_attributes.seen_hostnames`. Because the address is the identity, a device whose handshake
  never completes is identified all the same and appears in the registry and on the dashboard —
  which matters for the devices that pin their vendor's certificate and answer our ServerHello with
  a TLS alert: previously they stayed invisible no matter how often they connected. Unknown IPs are
  auto-registered with a dedicated database and `passthrough=ON`.
- **REST API**: allows managing ports, viewing statistics, listing unidentified devices,
  and downloading the CA certificate for manual installation on devices.
- **Frida script injection**: provides a dynamic instrumentation script for devices that
  implement certificate pinning (`GET /api/tls/frida/script.js`).
- **HTTP/1.1 parsing/serialization**: decrypted traffic is parsed and re-serialized with the
  [`h11`](https://github.com/python-hyper/h11) state machine (`parse_decrypted_http_request`,
  `serialize_http_response`) — no regex-based HTTP parsers are used. A response is written to the
  device **complete**: `SSLObject.write` splits the plaintext into records of at most 16 KiB and
  the output `MemoryBIO` hands back one read's worth, so draining it with a single `read` left the
  rest encrypted inside the BIO and the connection closed right after it — vendor responses beyond
  ~49 KB arrived truncated. A full BIO (`SSLWantWriteError`) means "drain, then continue", never
  "this response ends here".
- **Large forwarded responses**: the upstream body is held in memory only up to 5 MiB. Beyond
  that it rolls to a spooled temporary file and the TLS writer streams it to the device in blocks
  (`ForwardedResponse.body_file`), so a firmware download costs one block of RAM instead of its own
  size — before, the 5 MiB cap was an outright `CloudForwardError` and the device got a 502. The
  hard cap is now 512 MiB, a disk guard rather than a memory guard.
- **Forward contract**: when the pipeline does not serve a local response, the behaviour depends
  on who terminates the connection.
  - **FastAPI HTTP handler**: with `signal_forward_to_cloud` enabled (a proxy is in front) it
    answers `action=forward` → **502** + `X-Action: forward` + `X-Original-Host` (the SNI), and a
    downstream nginx catches that signal and re-routes loop-free; otherwise it calls
    `adapter.forward_to_cloud()` itself and **replays the vendor response verbatim** (status,
    headers and raw body bytes — see `_upstream_response`). `action=no_fallback` → **501**.
  - **TLS MITM listener**: it terminates TLS itself, so no proxy downstream can see (let alone
    act on) an `X-Action` header — the device would just receive a bare 502. This path therefore
    performs the real upstream exchange itself (`_forward_upstream`) and replays the vendor's
    status/headers/bytes; only a genuine upstream failure answers 502. The `X-Action` contract
    applies to the HTTP handler behind a reverse proxy, **not** to this listener.

### 2.2 TrafficSelector (`core/traffic_selector.py`)

**Role**: decides whether a request should be intercepted (processed by the local pipeline) or
passed through (forwarded directly to the cloud).

- **Priority-based rule evaluation**: rules are ordered by priority (descending). The first
  matching rule determines the action.
- **Match types**:
  - `CIDR`: match on IP range (for local traffic).
  - `HOSTNAME`: match on hostname pattern with wildcards (for external traffic).
  - `VENDOR`: match on vendor code (e.g. `ty`, `tl`, `zh`, `hr`).
  - `DEVICE_ID`: match on specific device ID.
- **Available actions**:
  - `INTERCEPT`: traffic is processed by the local edge AI pipeline.
  - `PASSTHROUGH`: traffic is forwarded directly to the cloud without processing.
- **Default action**: configurable; in the absence of matching rules, the default action applies
  (usually `INTERCEPT`).
- **Hot-reload**: rules are automatically reloaded when the configuration changes.
- **Wildcard matching**: hostname wildcard patterns are translated to regex with
  [`fnmatch.translate`](https://docs.python.org/3/library/fnmatch.html) (stdlib) rather than a
  hand-rolled `*` → `.*` conversion.

### 2.3 LearningOrchestrator (Pipeline) (`core/pipeline/`)

**Role**: central orchestrator that manages the learning and production cycle for each
device. Coordinates BufferManager → LLMRouter → DecipherIngest → PatternEngine.

- **Operational modes**:
  - `LEARNING`: intercepts requests and responses, buffers them, sends them to the LLM for analysis,
    saves learned patterns.
  - `PRODUCTION`: matches incoming requests against learned patterns; if the match is
    sufficient, serves a local response; otherwise forwards to the cloud (with different strategies).
  - `HYBRID`: combines learning and production simultaneously.
- **Auto-switch**: a background scheduler checks devices every 60 seconds. A device is promoted to
  production when auto-promotion is enabled (`learning.auto_switch_to_production`), it holds at least
  `learning.min_patterns_for_production` patterns and 50 hit/miss samples in its rolling window, and its
  rolling match rate reaches `learning.min_match_rate_for_production` (default 80%).
- **Learning measures what it would serve**: a learning request is still forwarded and captured, but the
  engine also runs a *shadow match* against the patterns learned so far and records whether it would have
  served it. Before this, every learning request recorded a miss, which pinned the rate at 0% and made
  auto-switch unreachable.
- **Rollback**: in production a rate below `ROLLBACK_MATCH_RATE` (90%) reverts the device to learning —
  but only while its `auto_switch_enabled` flag is on, so a device promoted or pinned by hand is left
  alone. A mode change resets the device's match counters, so the new mode is judged on its own traffic.
- **Real-time match rate tracking**: `hits / (hits + misses) × 100%` over the rolling window
  (`recent_results`, up to 1000 samples). Errors are counted separately and are neither hits nor misses.

**Device lookup is cached (anti-N+1).** `handle_request()` resolves the device
via `DatabaseManager.get_device()`, which serves `DeviceRegistry` rows from a
bounded `TTLCache` (5-minute TTL, 2048 entries, in `core/database.py`) instead
of issuing a SELECT per request. The cache is purely **lazy/on-demand**: it only
queries the core DB when a request first arrives, and the expired TTL is only
re-checked on the next access (no background reload). When a device is silent
no DB access happens. The cache is invalidated on every mutation that changes
a registry row (`update_device_mode`, `update_device_llm_config`,
`update_device_auto_switch`, `update_device_match_threshold`,
`update_device_context_buffer_size`, `update_device_context_notes`,
`delete_device`) — see `invalidate_device_cache()`.

#### 2.3.1 BufferManager (`core/pattern_db/buffer_manager.py`)

**Role**: accumulates correlated request/response pairs in a sliding window buffer until
the configured capacity is reached, then signals a flush to the LLM.

- **Accumulation**: receives already-correlated pairs from the pipeline and stores them in the
  device's database (`LLMContextBuffer` table) with an estimated byte size.
- **Sequence**: each pair receives a progressive sequence number to maintain chronological
  request order.
- **Configurable capacity**: each device has a configurable maximum buffer limit
  (default 512 KB) settable in `DeviceRegistry.context_buffer_size`.
- **Flush**: when the buffer exceeds the maximum capacity, `add_pair()` returns `True` to
  signal that it's time to send to the LLM.
- **Background, single-flight**: the flush is scheduled as a background task and the response path
  returns immediately, so the LLM round-trip never blocks a device request. A `FlushCoordinator` owned
  by the orchestrator keeps it single-flight **per device** across pipeline rebuilds, and the public
  `flush_and_learn` takes the same per-device lock, so a manual flush never re-sends pairs a running
  flush is analysing. A failed or crashed automatic flush waits out a 60 s cooldown instead of
  re-firing on every following response (the pairs stay buffered for the retry), and shutdown cancels
  running flushes before the LLM client and the databases are closed.
- **What a flush marks**: a flush sends a *snapshot* of the buffer and marks exactly the pairs it sent
  (`flush_selected`, which also keeps the size accounting exact). Pairs captured while the LLM was
  working stay buffered for the next cycle — marking every unflushed row would have discarded that
  traffic without ever analysing it.
- **Tolerant of replies that ignore the requested shape**: a bare list is accepted, a scalar fails the
  analysis, null fields fall back to defaults, non-object patterns/responses/mappings are skipped,
  confidence and status codes are coerced, and an explicit empty pattern list no longer invents a
  `POST /unknown` pattern.
- **Export/Import**: supports the portable `.ride-capture.json` format via
  `export_capture()` and `import_capture()`, validated against a JSON schema via `Validator`.
  This allows sharing traffic traces between users without exposing sensitive data.
- **Capture import (`core/sniffer/`)**: `POST /api/devices/{id}/sniffer/import` parses a
  HAR, PCAP, PCAPNG or `.ride-capture.json` file and feeds it through the same `import_capture()`
  path, so traffic captured outside the proxy (browser DevTools, Wireshark) reaches the buffer
  without the device ever being pointed here. The format is detected from the file extension and
  then from the magic bytes; PCAP/PCAPNG must carry **cleartext HTTP**, because a TLS payload
  cannot be reconstructed. A capture that parses to zero pairs returns `200` with a `warning`
  instead of looking like a successful empty import.
- **Cache cleanup**: after flushing, the device's `SessionCache` is cleared for the
  next learning cycle.

#### 2.3.2 LLMRouter (LLMDecipherService) (`core/llm/` & `core/llm_decipher.py`)

**Role**: sends buffered request/response pairs to a configurable LLM for protocol
analysis and field deciphering. Modularized in `core/llm/` (`service.py`, `client_pool.py`, `profiles.py`, `prompts.py`) with `core/llm_decipher.py` maintained as a backward-compatible façade.

- **Modular Architecture (`core/llm/`)**:
  - `core/llm/service.py`: core `LLMDecipherService` managing decipher flows, validation, and batching.
  - `core/llm/client_pool.py`: pooled HTTP and OpenAI clients with lazy initialization.
  - `core/llm/profiles.py`: profile configuration models, chain resolution, and purpose-bound overrides.
  - `core/llm/prompts.py`: structured system and user prompt templates and JSON extraction.
- **Multi-provider**: supports any OpenAI-compatible API (OpenAI, local Ollama,
  vLLM, etc.) via configurable profiles.
- **LLM Profiles** (`LLMProfile`): each profile specifies `base_url`, `api_key`, `model_id`,
  `prompt_template`, `timeout` and `max_retries`. The `api_key` can be resolved from environment
  variables using `${VAR_NAME}` syntax.
- **Purpose-bound profiles** (`llm_decipher.task_profiles`): a purpose may be served by a
  dedicated profile — `correlation` (validate a weak match against the learned patterns),
  `flush` (analyse the buffer and learn) and `learning_context` (the flush grounded with the
  already-learned model). An unbound purpose falls back to the device profile and then to
  `default_profile`. Both the LLM page and the Configuration section edit them through
  `PUT /api/llm/settings`.
- **Single and batch deciphering**: `decipher_pair()` analyzes a single pair; `decipher_batch()`
  analyzes multiple pairs in parallel with `asyncio.gather()`.
- **Prompt construction**: the prompt is built from a template that includes the
  request, response, vendor database schema, recent patterns, and user context notes
  (`llm_context_notes`).
- **Response format**: the LLM must return structured JSON with `intent`, `fields`,
  `confidence`, `suggested_dp_codes` and `protocol_notes`. The JSON is extracted from
  markdown responses (```json ... ``` fences) and repaired when malformed/truncated with the
  [`json_repair`](https://github.com/mangiucugna/json_repair) library (see `_parse_llm_json`).
- **Cache**: deciphered results are cached in memory (TTL: 1 hour) to
  avoid redundant LLM calls.
- **Weak-match validation** (`validate_match()`): when the local engine returns a pattern whose
  score is below the device `match_threshold`, the request would normally be forwarded to the
  cloud. If a profile is bound to the `correlation` purpose, the LLM is asked to confirm the
  learned pattern against the incoming request first, and only a positive verdict serves it
  locally. Every failure mode — unbound purpose, provider error, unparseable answer — keeps the
  normal miss behaviour, so validation can never make matching worse than it was.
- **Retry with backoff**: in case of timeout or HTTP error, retries up to `max_retries` times with
  exponential backoff (1s, 2s, …) driven by the [`tenacity`](https://github.com/jd/tenacity)
  library (shared helpers in `core/retry.py`).

#### 2.3.3 Shared helpers (`core/pattern_utils.py`)

Small pure helpers reused across modules to avoid copy-paste divergence:
- `dot_to_dpath(path)`: converts dot/bracket path notation (`a.b[0].c`) to dpath slash
  notation. Used by `PatternEngine` and the modification engine. Memoized with `lru_cache`.
- `safe_float(value, default=0.0)`: parses a float from untrusted LLM output (e.g. `"high"`,
  `"90%"`, `0.9`) without raising, falling back to `default` on garbage. Used by
  `LLMDecipherService` and `DecipherIngest` (callers pass their own default explicitly).

#### 2.3.4 DecipherIngest (`core/pattern_db/decipher_ingest.py`)

**Role**: takes the structured LLM output and transforms it into persistent patterns in the
device-specific database.

- **Input**: structured dictionary with key `"patterns"` containing a list of patterns.
- **Operation**: for each pattern, creates:
  - A `RequestPattern` with method, path pattern, protocol, required headers, body schema,
    query param keys, intent, and confidence.
  - A `ResponseTemplate` linked to the pattern, with status code, header/body template,
    field mappings, and expected variables.
  - One or more `FieldMapping` entries that link request fields (`source`) to response
    fields (`target`), with transformation type (direct, enum, formula) and confidence.
- **Statistics update**: increments `patterns_learned` and `templates_created` in the
  device's `MatchStats`.
- **Export/Import**: `export_patterns()` produces a portable `PatternDB` (`.ride-pattern.json`
  format); `import_patterns()` loads patterns from a portable file, validating them
  against a JSON schema via `Validator`.

#### 2.3.5 PatternEngine (`core/pattern_db/pattern_engine.py`)

**Role**: matches incoming requests against learned patterns and builds local responses
with state variable resolution and safe formula evaluation.

- **Pattern matching**: `find_best_match()` computes a similarity score (0.0–1.0) between the
  incoming request and each known pattern. Method and path always count; the other dimensions join the
  divisor **only when the pattern constrains them**, so a pattern is scored against what it asks for
  instead of being penalised for what it does not:
  - **Method match** (30): HTTP method equality.
  - **Path similarity** (30): path matching with `{id}` placeholder support. A query string is stripped
    from the incoming path first, so `/poll?ts=1` still matches a `/poll` pattern (the query is matched
    through the query-parameter dimension instead). A literal segment that differs scores **0, with no
    partial credit**: those segments carry the command itself (`on`/`off`, `set`/`get`, device A vs
    device B), and counting them as a fraction of a match served the response of one command to another
    as soon as the total crossed the threshold — `/api/v1/light/on` scored 0.75 against
    `/api/v1/light/off`. `{placeholder}` segments still match any value.
  - **Required headers** (15, only when the pattern lists some): how many are present.
  - **Query params** (10, only when the pattern lists some): how many are present.
  - **Body schema** (15, only when the pattern models a body or the request carries one): key
    correspondence; a request body against a body-less pattern scores 0 on a counted dimension.
  - An exact method+path replay therefore scores **1.0** against a divisor of 60. With the previous fixed
    divisor of 100 it was capped at 0.75 — below the 0.85 default `match_threshold` — so such a pattern
    could never be served locally.
  - `http` and `https` count as one protocol family when filtering: a pattern learned over plain HTTP
    still matches the same request once it arrives over TLS.
- **Pattern identity** (`core/pattern_db/ids.py`): a learned pattern is keyed by
  `(kind, method, protocol, path)` with 64 bits of SHA-256. Method and protocol used to be left out, so
  `GET /api/ctl` and `POST /api/ctl` produced the *same* id and the second write overwrote the first —
  path, body template, status code. The old digest was 32 bits, cheap to collide on purpose, and the
  path comes from LLM output the device's traffic can influence. Rows written by an older version are
  still found through `legacy_pattern_id()` and are reused when their stored method matches the command
  being learned, so an existing device is not duplicated on the first re-flush; a row whose method is
  unknown is not reused, so nothing is overwritten on a guess. A pattern that does not carry a protocol
  inherits the **device's** (`LearningPipeline._device_protocol`): the default was the literal `http`,
  which left every pattern of an MQTT, CoAP or Modbus device permanently unmatchable.
- **Local response construction**: `build_local_response()` starts from a `ResponseTemplate` and:
  1. Applies `field_mappings` to transfer values from the request or device state to the response.
     Body and headers are **deep-copied** first, so a mapping writes into this response only and never
     into the cached template (one request's values used to leak into every later response).
  2. Resolves template variables `{state.variable_name}`, `{request.path.some_field}` and `{uuid}`.
     A string that is exactly one placeholder keeps the value's type (a boolean stays a boolean, `0`
     stays `0`, `False` does not become `""`); a placeholder inside a longer string is rendered the way
     JSON writes it; a missing value is still an empty string.
  3. Supports transformations: `direct` (direct copy), `enum` (value mapping), `formula`
     (safe arithmetic expressions evaluated via AST walker).
  4. Addresses lists by index in both path styles (`items[0].v` and `items.0.v`), and applies each
     mapping **in isolation**: one that cannot be written is logged and skipped, keeping the template's
     own value instead of failing the whole response.
- **State Management**: each device has a `DeviceStateStore` that maintains persistent
  state variables (e.g. current temperature, operating mode) and virtual sensors.
- **Virtual sensors**: simulated sensors that aggregate state data and apply formulas (e.g.
  moving average, unit conversion).
- **Formula safety**: pattern formulas are evaluated via the
  `simpleeval` library (restricted to arithmetic operations, comparisons,
  and basic math functions — no `eval`/`exec`), replacing the hand-rolled
  AST interpreter — no attribute access, imports, or arbitrary calls, so code injection is prevented.
  Formulas are also bounded by **result size**, since `simpleeval` only caps each operand: an integer
  result above 4096 bits is refused (power, multiply, left shift), `%` formatting refuses a field wider
  than 100 (and byte formatting), `random(lo, hi)` is an allow-listed function instead of a regex rewrite
  applied over substituted device values, and a formula whose substituted form exceeds 16 KiB is refused
  — which also bounds what the parse cache holds per entry.
- **Caching and staying in step**: patterns can be loaded from `.ride-pattern.json` files into memory
  for ultra-fast matching without touching the database, and the engine serves that in-memory set
  **exclusively** once it has one — so the set has to follow the device database. `PUT`/`PATCH`/`DELETE`
  and pattern import re-sync the engine (a sync that leaves nothing drops the in-memory set), the export
  directory next to the device databases is scanned on load (its hash-named files load as *snapshots*,
  never as seeds, so a deleted pattern is not resurrected), file-supplied sets are remembered as *seeds*
  and merged into every re-sync, and state variables always come from the device header, their canonical
  home. Matching is handled entirely by `PatternEngine`; the legacy `PatternMatcher` class was dead code
  and has been removed (the engine path is the single source of truth).
- **A response belongs to an endpoint, not to an intent**: two learned endpoints can share an intent
  (the model reused one, or both are "unknown"), so responses are keyed by their endpoint/pattern id.
  The matcher and the importer use the shared `response_for_endpoint()` helper, which prefers a response
  naming the endpoint's id and falls back to intent-only triggers so hand-written pattern files keep
  working. Exported responses list their endpoint's id as a trigger ahead of the intent.
- **Web UI pages**: the static `webui/*.html` pages (`/`, `/config`, `/patterns`,
  `/patterns/{id}`, `/options`) are read from disk **once** and served from an in-memory cache
  (`_WEBUI_HTML_CACHE`), avoiding repeated blocking file I/O inside the async
  handlers. A page missing at first request is *not* cached, so it is picked up
  if created later.
- **Page routes come before the proxy catch-all**: the device proxy is registered as
  `/{vendor}/{path:path}`, which happily matches any single-segment path. Routes are resolved in
  registration order, so a page route placed after it is unreachable: `/patterns` used to be
  swallowed this way and answered with the proxy's `Protocol 'patterns' not supported`. The
  Patterns UI is served at both `/patterns` (lists the devices) and `/patterns/{device_id}`.

#### 2.3.6 Sniffer Capture Ingestion (`core/sniffer/`)

**Role**: ingests external network traffic captures into the device buffer for offline protocol deciphering and training unpinned models.

- **Universal Format Ingestion**:
  - **HAR (`core/sniffer/har_parser.py`)**: parses HTTP Archive traces exported from browser Developer Tools, Proxyman, or Charles Proxy. Reconstructs JSON, text, or binary payloads into HTTP request/response pairs.
  - **PCAP / PCAPNG (`core/sniffer/pcap_parser.py`)**: decodes raw packet captures using [`scapy`](https://scapy.net/). Reassembles TCP streams, parses cleartext or decrypted HTTP exchanges, extracts request/response pairs with method, URL, headers, and body payloads.
  - **.ride-capture.json (`core/sniffer/service.py`)**: native portable capture format.
- **SnifferService (`core/sniffer/service.py`)**: automatically detects file formats based on magic bytes (`pcap`, `pcapng`, `har`, `json`) and file extensions, coordinates parsing into `RawPairWithResponse` records, and populates the device's `LLMContextBuffer`.
- **API and UI Integration**:
  - `POST /api/devices/{device_id}/sniffer/import`: accepts `multipart/form-data` uploads or raw request bodies.
  - Dashboard Buffer UI: provides a file upload button and drag-and-drop ingestion directly into the selected device buffer.
- **CLI Tool (`core/sniffer/cli.py`)**:
  - Allows command-line import: `python -m core.sniffer import --file <path> --device <device_id> [--url <server_url>]`.
  - Can import directly into local databases (reading configured `device_db_dir`) or upload to a running server instance over HTTP.

---

## 3. Request/Response Correlation

Correlation occurs in the pipeline (`pipeline.py`) and links a device request
to the corresponding cloud response. The mechanism is designed to work with HTTP/1.1,
HTTP/2, WebSocket, CoAP, MQTT, and other protocols.

**Correlation strategies**:

1. **Connection tracking**: requests and responses traversing the same TCP connection
   are temporally associated.
2. **Sequence numbers**: for protocols that support them, sequence numbers are extracted
   and used as the correlation key.
3. **Correlation IDs**: `X-Request-ID`, `X-Correlation-ID` or equivalent headers are used
   to match requests and responses.
4. **Wait timeout**: if a response does not arrive within a configurable timeout (default 30s),
   the request is considered orphaned and discarded.

**Data structure**: each correlated pair is stored in `SessionCache` as:

| Field | Description |
|---|---|
| `correlation_key` | Unique key for matching (connection + seq or correlation ID) |
| `method`, `path`, `headers`, `body` | Original request |
| `response_status`, `response_headers`, `response_body` | Correlated response |
| `correlated` | Boolean flag indicating whether the pair is complete |
| `in_buffer` | Boolean flag indicating whether it has already been sent to the BufferManager |

After correlation, the pair is passed to `BufferManager.add_pair()` for accumulation.
The `SessionCache` is cleared on every buffer flush.

---

## 4. Per-Device Database

**Foundational principle**: each IoT device has its own dedicated protocol database.
This completely isolates learned patterns, preventing interference between different devices
(even from the same vendor) and ensuring each device operates independently.

### 4.1 Architecture

```
┌─────────────────────────────────────────────┐
│  Core Database (SQLite / PostgreSQL)         │
│                                               │
│  DeviceRegistry        ModelRegistry          │
│  ┌─────────────────┐  ┌──────────────────┐   │
│  │ device_id: str   │  │ model_id: str    │   │
│  │ vendor: str      │  │ device_id: str   │   │
│  │ device_type: str │  │ version: str     │   │
│  │ ip_addresses: [] │  │ framework: str   │   │
│  │ mode: str         │  │ model_path: str │   │
│  │ database_url: str?│  │ input_schema:   │   │
│  │ ...              │  │ output_schema:   │   │
│  └─────────────────┘  └──────────────────┘   │
├──────────────────────────────────────────────┤
│  Device DB #1 (per-device, e.g. 192.168.1.42)│
│                                               │
│  RequestPattern   ResponseTemplate            │
│  FieldMapping     LLMContextBuffer            │
│  SessionCache     MatchStats                  │
│  InterceptedRequest                           │
│                                               │
├──────────────────────────────────────────────┤
│  Device DB #2 (per-device, e.g. 192.168.1.77)│
│  ... same tables ...                          │
└──────────────────────────────────────────────┘
```

### 4.2 Per-device database components

| Table | Purpose |
|---|---|
| **DeviceRegistry** | (Core) Central registry. Maps each `device_id` to its vendor, type, IP, operating mode, match threshold, LLM config override, and buffer size. |
| **RequestPattern** | Learned request patterns. Includes method, path pattern, required headers, body schema, deciphered intent, and confidence. |
| **ResponseTemplate** | Local response template. Links to a pattern, specifies status code, header/body template, field mappings, and expected variables. |
| **FieldMapping** | Field-to-field mapping between request and response. Supports transformations: `direct`, `enum` (with value map), `formula` (arithmetic expressions). |
| **LLMContextBuffer** | Sliding window buffer of request/response pairs not yet sent to the LLM. Each entry has an estimated byte size and a `flushed` flag. |
| **SessionCache** | Temporary cache for request/response correlation. Cleared after each buffer flush. |
| **MatchStats** | Statistics: total requests, local hits, cloud misses, errors, match rate percentage, patterns learned, buffer size at the last flush/delete. Live pending occupancy (`current_buffer_size_bytes` in the stats API, `ride_api_buffer_size_bytes` gauge) is computed from the unflushed buffer rows, so it is accurate in both disk and RAM buffer backends. |
| **InterceptedRequest** | Raw history of intercepted requests. Used for audit, debugging, and training on-device ML models. |

### 4.3 IP-based Routing

`DatabaseManager.resolve_device_id(ip_address)` determines which device a given source IP
belongs to by searching the `ip_addresses` list of each `DeviceRegistry`. This is the
central mechanism for IP-first routing: **the source IP is the key to the device's
database**. IP validation and classification (private/loopback) use the stdlib
[`ipaddress`](https://docs.python.org/3/library/ipaddress.html) module.

A client whose address belongs to **this machine** is never a device: no record, no buffered
pair, no entry in the device/port lists, and no interception. Two cases, one predicate
(`core.upstream_resolver.self_connection_reason`): `loopback` for `127.0.0.0/8` / `::1` /
IPv4-mapped and zonal forms (`is_loopback_ip`), and `own-address` for any other address the
host answers on — a process on this box reaching the proxy at its own LAN IP looked exactly
like a device, and was captured as one. The address list comes from `psutil` when available,
then the host's own name and the default route; a miss fails safe (that traffic is treated as
a device again, as before).

### 4.4 Custom Databases & Connection Pooling (`DeviceDatabasePool`)

Each device can have a completely separate database (custom URL) via the
`DeviceRegistry.database_url` field. This allows physically isolating data from different
devices (e.g. on separate volumes or PostgreSQL clusters). By default, all devices share
a single SQLite database with per-device tables.

Device database engine lifecycles, connection pooling, and disk cleanup are delegated to
`DeviceDatabasePool` (`core/database/`):
- **Lazy Engine Creation**: per-device async SQLAlchemy engines are instantiated and cached on demand.
- **Connection Isolation**: manages SQLite WAL mode, pool timeouts, and session factories per device.
- **Safe Unlinking**: on device deletion, unlinks the SQLite database and handles any OS errors while cleaning up `-wal` and `-shm` sidecar files.

---

## 5. Failure Management and Resilience (`core/resilience.py`)

The resilience module verifies that devices can operate independently of the vendor's
cloud. Key features:

- **Cloud Independence Verifier**: REST API that tests whether a device can operate without the
  vendor's cloud. A device is reported as independent only when it is in production mode, has
  patterns and high-confidence templates, **and** its measured match rate reaches
  `AUTO_SWITCH_MATCH_RATE`; recognising request shapes alone is not treated as proof that the
  device behaves correctly without its cloud.
- **Auto-switch scheduler**: runs every 60 seconds and evaluates the match rate of each device.
- **Configurable thresholds**: the promotion thresholds are read from the `learning` section
  (`min_match_rate_for_production`, default 80%, and `min_patterns_for_production`, default 10);
  the module constants below are the fallbacks used when that config cannot be read:
  - `AUTO_SWITCH_MATCH_RATE` = 99% (fallback promotion threshold).
  - `ROLLBACK_MATCH_RATE` = 90% (revert to learning).
  - `MIN_PATTERNS_FOR_SWITCH` = 10 (minimum patterns to consider switching).
  - `MIN_TOTAL_REQUESTS` = 50 (minimum hit/miss samples in the rolling window for reliable statistics).
- **Forwarding loop prevention**: the `UpstreamResolver` resolves cloud names directly via
  public DNS (8.8.8.8 / 1.1.1.1, dual-stack IPv4+IPv6), bypassing local DNS
  (a local DNS server/a DNS filter/an external DNS filter Home) to prevent the proxy from re-inserting itself. Resolution
  results are cached with a TTL by the [`cachetools`](https://github.com/tkem/cachetools)
  `TTLCache` (in `core/upstream_resolver.py`).

---

## 6. On-the-Fly Modification (`core/modification.py`)

Real-time modification engine that allows altering requests and responses on the fly according to
configurable rules. It is **active in the HTTP serving path**: before the orchestrator local-match,
`process_request()` runs the rules on the intercepted request (mutating it in place so the pipeline
sees the transformed request); when a local response is served, `process_response()` runs the rules
on it and the result is normalised back to the `{status_code, headers, body}` wrapper. Supports:

- Header, body, query parameter modification.
- JavaScript/CSS injection for debugging.
- Selective logging of modified traffic (`modifications.jsonl` audit log).
- Rules based on regex patterns, HTTP methods, and specific paths.
- JSON field access and updates via dot/bracket paths (`a.b[0].c`) are read/written with the
  [`dpath`](https://github.com/akesterson/dpath-python) library (`_get_json_path`/`_set_json_path`).

---

## 7. Specialized Protocol Adapters (`adapters/`)

The system includes adapters for non-HTTP IoT protocols, each in a dedicated directory:

| Adapter | Protocol | Purpose |
|---|---|---|
| `mqtt/` | MQTT | Pub/sub bridge for cloud-based MQTT devices |
| `coap/` | CoAP | Constrained Application Protocol devices |
| `shelly/` | Shelly API | Shelly-specific device adapter |
| `zigbee/` | Zigbee | Bridge for Zigbee coordinators |
| `zwave/` | Z-Wave | Bridge for Z-Wave controllers |
| `thread_matter/` | Thread / Matter | Bridge for Matter over Thread devices |
| `modbus/` | Modbus | Bridge for industrial Modbus TCP devices |
| `base/` | — | Abstract base class for all adapters |
| `example/` | — | Template for creating new adapters |

Each adapter implements the `InterceptedRequest` interface to normalize requests and responses
from different protocols, allowing the core to process them uniformly.

### 7.1 Unified Protocol Architecture (`ProtocolDefinition`)

Following the protocol convergence refactoring, adapters (`adapters/`) and protocol servers (`core/protocol_servers/`) are unified into a cohesive package architecture:
- **Standardized Package Structure**: Each protocol directory under `adapters/<protocol>/` contains:
  - `adapter.py`: Protocol normalizer (`ProtocolAdapter`).
  - `definition.py`: `ProtocolDefinition` descriptor tying the adapter class, server plugin, configuration key, and metadata.
  - `server.py`: Network server plugin (`ProtocolServerPlugin`), for protocols providing a native socket listener or bridge (MQTT, CoAP, Modbus, Zigbee, Z-Wave, Matter).
- **`ProtocolDefinition` (`adapters/base/definition.py`)**: Unified contract that binds adapter normalizers and network server plugins together.
- **Entry Points & Dynamic Discovery**: Protocols are exposed via standard entry points (`ride_the_api.protocols`, `ride_the_api.adapters`, `ride_the_api.protocol_servers`) and pre-registered in `STANDARD_PROTOCOL_DEFINITIONS`.

---

## 8. Portable Formats

The system supports two portable formats for sharing and reusing learning data
between users:

### 8.1 `.ride-capture.json` (CaptureDB)

Contains raw intercepted traffic traces (request/response pairs) in JSON format.
Used for:
- Sharing anonymized traces between users.
- Starting learning on a device without having to intercept live traffic.
- Offline debugging and analysis.

### 8.2 `.ride-pattern.json` (PatternDB)

Contains deciphered patterns, response templates, field mappings, and state configuration.
Used for:
- Distributing already-learned patterns to new devices of the same model.
- Backing up and restoring learning state.
- Collaborative pattern validation among community users.

Both formats are validated via JSON schema and support automatic obfuscation of
sensitive data (device IDs, MAC addresses, serial numbers).

### 8.3 DeviceModel v2 (portable superset of PatternDB)

Since the v2 work, `.ride-pattern.json` is the serialized form of the canonical
**`DeviceModel`** (`core/pattern_db/schemas.py`), a portable superset of the v1
`PatternDB`. It is sufficient to clone a device on a second installation without
re-learning it (no LLM/cloud required within the limits of the contained
knowledge). The v2 root keeps the v1 building blocks at the top level
(`commands` + `responses` + `interactions` + `state_variables` +
`virtual_sensors`) and adds:

- **`protocol`** (`ProtocolInfo`): transport, security, proprietary flag,
  identity, ports, handler and confidence — produced by the first-flush LLM
  identification (`mode="auto"`), not a protocol handler.

- **Ingress protocol consumption (PR #198):** the resolved protocol — from the
  hierarchy `ip_profiles > device_meta(connection_mode) > ingress_default` via
  `DatabaseManager.resolve_device_protocol()` — is consumed **at the ingress
  adapters**: `server._select_handler_adapter()` picks the protocol adapter
  first by vendor, else by the resolved protocol, and both the TLS and
  protocol handlers pass the resolved protocol into `pipeline.handle_request()`.
  **Known limit (verified later):** inside `handle_request` the `protocol`
  argument is still unused (`# noqa: ARG002`) — behaviour is selected from
  `device.mode` (production/hybrid/learning) only, and there is no per-protocol
  *native* handler branch after identification yet (open question M10). The
  first flush never routes: a connection arrives on its physical channel (TLS
  handler only ever sees decrypted HTTPS, each protocol server only its own
  protocol) and falls back to `ingress_default` until a flush writes a stable
  `connection_mode`.

- **`observation_history`**: learned traffic history used as grounding for
  synthesising replies to requests never seen before.

```
TRAFFIC → PROTOCOL LAYER → OBSERVATION → AUTO / PROTOCOL IDENTIFICATION
        → LLM LEARNING (batch) → DEVICE MODEL → DEVICE DB
        → COMPILED RUNTIME → LOCAL RESPONSE
```

**First flush (AUTO):** the buffer's first flush instructs the LLM to return a
structured `protocol_info` object that identifies transport / protocol /
security / proprietary-vs-standard / identity / handler / confidence. This is
persisted to the device header and recovered by `export_device_model`.

**Subsequent flushes (model delta):** later flushes ask the LLM for a JSON
*delta* over `commands` / `responses` / `interactions` /
`state_variables` / `virtual_sensors`; `merge_device_model`
(`core/pattern_db/decipher_ingest.py`) upserts it idempotently into the device
DB by deterministic IDs. The LLM is never on the runtime critical path (flush
is async) and produces a structured model update, not raw SQL rows.

**Runtime:** the `PatternEngine` matches on the v1 `PatternDB` projection
(`DeviceModel.to_pattern_db()`); the in-memory compiled model
(`_cached_patterns`) answers requests and — when the cache is warm — the Device
DB is NOT queried per request (the cache is used exclusively). If a device has
no warm cached model (never auto-loaded, never exported/imported), the engine
falls back to a per-request DB scan of `RequestPattern`/`ResponseTemplate`.
Today there is no guarantee that every served device has a warm cache, so the
"DB out of the hot path" goal is only met for devices that have completed an
export/sync or auto-load; enforcing a compile-on-load invariant (a `DeviceModel`
loaded into memory before serving) is a planned hardening step (phase E1).

**Export path:** when a device has a learned protocol header, both the runtime
sync (`pipeline._export_and_sync_patterns`) and the HTTP API export
(`GET /api/devices/{id}/patterns/export`) emit the v2 `DeviceModel` (goal #11:
`.ride-pattern.json` = complete clone). Legacy devices that never completed a
first-flush AUTO identification fall back to the v1 `PatternDB` shape. The
HTTP import route dispatches a v2 body to `import_device_model` (preserving
v2-only fields) instead of dropping them via the v1 `PatternDB` parser.

The LLM must learn **semantics and behaviour** of the device; for standard
protocols (Modbus TCP, MQTT, CoAP, HTTP, WebSocket) the protocol handler
interprets the wire format while the LLM learns the meaning; for unknown or
proprietary protocols the LLM analyses Observation batches directly.

---

## 9. Request Lifecycle Summary

```
1. IoT Device → [TLS MITM Server]                    (TLS termination, SNI extraction)
2. [TLS MITM Server] → [TrafficSelector]              (decide: intercept or pass?)
3. [TrafficSelector] → PASSTHROUGH → [UpstreamResolver] → Cloud
                   ↘ INTERCEPT → [Pipeline (LearningOrchestrator)]

   If INTERCEPT and in LEARNING mode:
4. [Pipeline] → Request/response correlation   (connection tracking / seq # / correlation ID)
5. [Pipeline] → BufferManager.add_pair()          (sliding window accumulation)
6. If buffer full → BufferManager.flush()         (signal ready for LLM)
7. [Pipeline] → LLMDecipherService.decipher_batch() (LLM analysis)
8. [LLMDecipherService] → DecipherIngest.ingest()     (save patterns to device DB)
9. [DecipherIngest] → BufferManager.clear_cache()     (prepare next cycle)
10. The original cloud response is forwarded to the device (transparent)

   If INTERCEPT and in PRODUCTION mode:
4'. [Pipeline] → PatternEngine.find_best_match()     (similarity score against patterns)
5'. If score ≥ threshold → PatternEngine.build_local_response() → local response
6'. If score < threshold and production_no_fallback → 501 (conclusive local-only)
7'. If score < threshold and signal_forward_to_cloud → nginx forwards to cloud
8'. If score < threshold and no flag → forward + learning from the miss

   Offline / Sniffer Ingestion (External captures):
1". External Capture (HAR / PCAP / PCAPNG / .ride-capture.json)
2". WebUI / API / CLI → SnifferService (magic bytes / extension detection)
3". Reconstruct HTTP pairs → BufferManager.add_pair() (ingest into device DB)
4". Manual or auto flush → LLMDecipherService → DecipherIngest → Local patterns

   Auto-switch (60s scheduler):
     match_rate ≥ 99% → LEARNING → PRODUCTION
     match_rate < 90% → PRODUCTION → LEARNING
```

---

## 10. DNS Interception (`core/dns_server.py`)

A device reaches its vendor cloud by name, so the name is where interception has to
start. This server is the piece that makes that possible without breaking anything else.

- **Intercepted names** are resolved in this order: an exclusion the operator wrote
  (`dns.exclude`) wins over everything; then a hostname a registered protocol adapter declares
  (`vendor_hostnames`); then the *shipped default* exclusions (`ntp.*`, `*.local`, …); then
  `dns.intercept` (explicit); then `dns.intercept_all` (opt-in: answer *every* name). The two tiers
  of exclusion are the point: a hand-typed rule must never be overridden silently, while a default
  one must not neutralise a shipped adapter — an adapter owns the naming of the service it
  implements, so a service becomes interceptable by shipping its adapter, not by an operator
  appending its domains one at a time, which is how a per-service list drifts out of step.
  Intercepted names are answered by the proxy itself with
  `dns.answer_ip` (A) and an empty NOERROR for AAAA — NODATA keeps a dual-stack device
  on the IPv4 route we actually serve, instead of letting it prefer a v6 address we
  cannot answer.
- **Everything else is forwarded verbatim** to the upstream resolvers
  (`dns.dns_servers`, `dns.dns_servers_v6`), so the proxy can be the DNS for a whole
  network with nothing hijacked by accident. An upstream that is **this server itself** is
  skipped: forwarding a query to our own listening address brings it straight back through
  `handle_query` and forwards it again, up to the recursion limit (measured: 301 queries
  for one). The listening port is part of the test, so a different resolver on the same
  host (`127.0.0.1:5353`) is still a legitimate upstream; when no usable upstream is left
  the client gets SERVFAIL, which is what it would get anyway. A name no source claims is **never** guessed:
  guessing would silently black-hole a device. If the adapter registry cannot be read, interception
  falls back to `dns.intercept` alone — it never widens.
- **`dns.exclude` is what makes `intercept_all` safe**: the defaults (`ntp.*`, `time.*`, `ocsp.*`,
  `crl.*`, `*.local`, `*.lan`, `*.localdomain`) keep the clock, certificate revocation and local
  names out of the proxy, because hijacking those breaks devices without teaching anything.
- **The proxy never captures itself**: a client that *is* this machine is answered by the upstream,
  never by `intercept_all` — resolving our own queries to ourselves would be a loop, not a capture —
  and it is never written to the discovery log. A name in `dns.intercept` is still honoured for a
  local query, so a `dig` from the box itself shows the policy that is actually in force.
- **The capture buffer has two backends, and switching between them is lossless**: `disk`
  (the SQLite backend) writes buffered pairs into the per-device database, so they survive a
  restart; `memory` uses one process-shared in-memory engine, which is faster and volatile. The
  runtime switch copies the unflushed pairs into the new store *before* marking the old one
  flushed, then repoints the live buffers — flipping the flag and dropping the buffers, as it
  used to, either lost them (leaving RAM) or left them to be counted twice (leaving SQLite).
- **Nothing captured is explained, not silent**: every device payload carries a `capture` block
  (`state`, `reason`, `hint`) computed from the switches that would stop a capture — per-IP bypass,
  TLS passthrough (configured, or set automatically when a device refuses our certificate), device
  mode — evaluated in the order the runtime hits them. A bypassed, relayed or passthrough device is
  reported as such instead of looking like a broken pipeline, and the match counters (`total_requests`,
  `cloud_misses`, `recent_results`) are updated by the learning path too, which is the mode that
  captures pairs.
- **The proxy never captures itself**: a loopback client is answered by the upstream, never by
  `intercept_all` — resolving our own queries to ourselves would be a loop, not a capture — and it is
  never written to the discovery log. A name in `dns.intercept` is still honoured for a local query,
  so a `dig` from the box itself shows the policy that is actually in force.
- **What devices ask for is recorded** in the core DB (`dns_query_log`, one row per
  client + hostname + qtype with a hit counter, oldest pruned past a cap): the DNS port is the only
  place a device the proxy is *not* yet intercepting reveals the name it is about to talk to. Counters
  are aggregated in memory and flushed in batches, so no DNS answer ever waits for the database, and
  `/api/dns/*` (the dashboard's *DNS Discovery* panel) promotes a discovered name to `dns.intercept`
  and applies it live.
- When no upstream can answer, the client gets **SERVFAIL**: an honest failure, never a
  fabricated address.
- UDP and TCP (length-prefixed) are both served, on **IPv6 too** when `listen_host` is an
  any-address (`0.0.0.0` / `::`): a dual-stack device that asks over IPv6 is answered instead
  of timing out with nothing in the log. Port 53 needs `CAP_NET_BIND_SERVICE`; a port that
  cannot be bound is reported as a warning and never stops the service.
- A **truncated** answer (TC=1) is completed over TCP *upstream*, with the same resolver:
  passing the flag back to the client would make it retry over TCP and receive that same flag
  from us, forever. If the resolver cannot deliver it over TCP either, the client gets
  SERVFAIL rather than a loop.

### Who decides what is intercepted

The proxy is not meant to replace the network's resolver, and the split is deliberate:

- the **local resolver** (an external DNS filter Home, a DNS filter, a local DNS server) stays the DNS of the network and
  decides **which devices** are sent here — a per-client upstream DNS (an external DNS filter Home,
  a DNS filter) or a router/client rule;
- **this server** intercepts the names in `dns.intercept` for those clients, plus whatever
  `dns.intercept_all` deliberately widens it to, and forwards everything else.

So the *selection* is a resolver decision — one client at a time, reversible by removing
the upstream — and the *interception* is a proxy decision: one name at a time, explicitly
listed, unless the operator deliberately turns on `intercept_all` and lets the exclusions
draw the boundary instead. A device that is not sent here keeps talking to its vendor: nothing is
intercepted by accident, and a device that is sent here keeps resolving everything else normally.

The same server also works with the device (or the router) pointed straight at it, for a
deployment with no resolver of its own; and a resolver *rewrite*
(`ats.iot.vendor-cloud.example -> proxy`) is the third shape, which needs no upstream and
no DNS server of ours at all.

`tests/test_dns_server.py` covers the pattern matching, the synthesised answers and a
real socket round trip: an intercepted name is answered locally without asking anyone,
a different name is forwarded and comes back as the upstream's own answer.
`tests/test_dns_discovery.py` covers the policy (exclude > adapter claim > intercept >
`intercept_all`), the recorder's failure paths, the discovery API and the loopback rule;
`tests/test_dashboard_api_paths.py` checks that every path the panel fetches is routed.
