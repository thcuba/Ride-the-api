# Generic onboarding: from a profile to a working device

This is the documented path for any device that speaks JSON over MQTT in the dialect the
vendor-neutral `jsonmqtt` connector understands. There is no per-model Python: the device is
described by a reviewed profile (data), translated by a mapping table (data), and served by the
same connector and the same profile pipeline as every other device.

The path is deliberately cloud-independent: validation, installation, preflight, onboarding,
entities and discovery all happen on the local hub, and the connector talks directly to the
device's own MQTT broker. Nothing here calls a vendor cloud.

The walkthrough uses the shipped example profile
`core/device_profiles/example-air-quality-station.json` and the mapping used by the connector's
journey test. If your device is already described by that profile, start at step 1. If you are
writing a profile for a new device, do steps 0–2 first. Exact responses shown below come from
isolated runs against the real routes; see [Verified, and what is still open](#verified-and-what-is-still-open)
for the honest status of that evidence.

## 0. What you need

```sh
# the connector and the discovery publisher need paho-mqtt; the extra also carries the test broker
pip install -e ".[mqtt]"

# the server (config/config.yaml by default, API on :8911)
python -m core.server
```

| Piece | Why |
|---|---|
| A device profile JSON | Declares identity, version, firmware range, capabilities, state map, commands, cycles and checks. See [device profiles](device-profiles.md) for the schema. |
| A mapping table (inline or a JSON file) | Translates the device's wire identifiers (`siid.piid`, `siid.aiid`) and enum numbers into the names the profile uses. |
| A `connectors.jsonmqtt` config entry | Tells the connector which broker to connect to and which installed profile (`profile_id`) describes the device. |
| An MQTT broker both sides can reach | The device publishes its state and reads commands there; the hub also publishes Home Assistant discovery to the broker configured under `homeassistant` when you ask it to. |

Authentication: `security.auth_enabled` is `true` by default, so every `/api/*` call needs the
control-plane password from `config.yaml` in `X-API-Key`. If `security.password` is empty the API
is locked until you set one and restart. The examples below assume you set it in your shell:

```sh
export RIDE_API_KEY='the-security-password-from-config'
BASE=http://localhost:8911
```

If you disable authentication (`security.auth_enabled: false`), drop the `X-API-Key` header.

### Two details that avoid the common silent failures

- **`device_id` must equal the profile's `id`.** Onboarding registers the catalog device under
  `profile.id`; the connector registers its own `device_id`. If they differ you get two catalog
  entries: the onboarded one with no command handler (`no_handler`), and the connector's one
  with no profile (raw state names, no `state_map` translation).
- **Install the profile before starting (or restarting) the server.** Connectors are built once
  at server startup from `config.yaml`, reading the profiles present at that moment. Installing
  a profile or editing `connectors.jsonmqtt` takes effect on restart.

## 1. Inspect the profiles

```sh
# every readable profile, plus any file that failed validation
curl -s -H "X-API-Key: $RIDE_API_KEY" "$BASE/api/ha/profiles"
```

The response lists the shipped profiles (`example-air-quality-station` and `mova-dreame` by
default) under `profiles`, with unreadable or invalid files under `errors` as
`{"source": "...", "reason": "..."}` and a `count` of valid profiles. A broken profile for one
device never hides the others.

```sh
# one profile in full, together with the safety rule derived from its commands
curl -s -H "X-API-Key: $RIDE_API_KEY" "$BASE/api/ha/profiles/example-air-quality-station"
```

The response is `{"profile": {...}, "rule": {...}}`. The rule is the combined
quiet-hours/inhibit/exempt/choices/ranges rule that the safety gate will enforce for this device
(`exempt` lists commands such as `turn_on`, `reset_filter`; `choices` and `ranges` enforce the
declared `set_mode` and `set_fan_speed` values). An unknown id answers 404
`{"error": "unknown profile"}`.

## 2. Validate a profile you wrote

Start from the closest existing profile; see [device profiles](device-profiles.md).

If you have captured traffic, you can seed a draft first instead of writing the JSON by hand:

```sh
curl -s -X POST -H "X-API-Key: $RIDE_API_KEY" -H "Content-Type: application/json" \
  -d '{"meta": {"id": "example-air-quality-station"}, "mapping": {}, "samples": [], "use_llm": false}' \
  "$BASE/api/ha/profiles/draft"
```

The route returns `{"draft": {...}, "valid": ..., "errors": [...], "warnings": [...],
"provenance": {...}, "installed": false}` and never writes, installs or registers anything.
Samples are decoded payloads in the dialect described in [connectors](connectors.md). With
`"use_llm": true` a configured LLM proposes the parts the deterministic rules could not infer;
its fields are merged only where safe (`provenance.llm_fields` says which ones). A draft is a
proposal to review, not an installed profile: installation stays step 3.

Validation never writes anything and returns the same parsed profile the loader will use:

```sh
curl -s -X POST -H "X-API-Key: $RIDE_API_KEY" -H "Content-Type: application/json" \
  -d @core/device_profiles/example-air-quality-station.json \
  "$BASE/api/ha/profiles/validate"
```

- Accepted: HTTP 200 `{"valid": true, "profile": {...}}`.
- Schema failure: HTTP 422 `{"valid": false, "reason": "profile does not validate", "errors": [{"field": "...", "message": "...", "type": "..."}]}` — one entry per bad field.
- Body is not JSON: HTTP 400 `{"valid": false, "reason": "body is not valid JSON"}`.
- An internal validation failure: HTTP 500 `{"valid": false, "reason": "profile validation failed"}` — details stay in the server log.

The schema is strict on purpose: unknown fields (including anything that looks like a download
URL) are refused, and a state key outside the canonical vocabulary is an error rather than a
silently invisible entity.

## 3. Install the reviewed profile

```sh
curl -s -X POST -H "X-API-Key: $RIDE_API_KEY" -H "Content-Type: application/json" \
  -d @core/device_profiles/example-air-quality-station.json \
  "$BASE/api/ha/profiles"
```

Accepted response (HTTP 200):

```json
{
  "installed": true,
  "id": "example-air-quality-station",
  "version": "1.0.0",
  "path": "ridebase/profiles/example-air-quality-station.json",
  "replaced": false,
  "previous_version": null,
  "overrides_shipped": true
}
```

The body is the exact profile you reviewed; nothing is fetched or downloaded. The file is written
atomically as `<id>.json` in the installed profiles directory (`<device_db_dir>/../profiles`,
so `./ridebase/profiles` by default, next to the device databases — never inside a packaged
read-only bundle). The `path` in the response is shown relative to the server's working directory,
as in the captured run above. Re-posting the same id replaces the installed file and reports
`"replaced": true` with the `previous_version`. An installed profile overrides a shipped one with
the same id, which is how a reviewed newer version of a shipped profile is deployed. An id that
cannot be a file name answers HTTP 422 `{"installed": false, "reason": "profile id is not installable as a file name", "id": "..."}`;
a write failure answers HTTP 500 `{"installed": false, "reason": "profile could not be written"}`.

For a device shipped into a source checkout you may instead place the JSON in
`core/device_profiles/`, but the API install is the path that also works on an installed bundle.

## 4. Check the profile with preflight

```sh
curl -s -H "X-API-Key: $RIDE_API_KEY" "$BASE/api/ha/preflight?only=profiles"
```

Observed on a fresh hub with the two shipped profiles:

```json
{
  "ok": true,
  "counts": {"total": 3, "pass": 1, "warn": 0, "fail": 0, "skip": 2},
  "results": [
    {"id": "profiles.loaded", "ok": true, "outcome": "pass", "message": "2 profile(s) loaded", "detail": {"count": 2}},
    {"id": "profile.example-air-quality-station.jsonmqtt.broker", "ok": true, "outcome": "skip", "message": "device is not a host this deployment knows; the profile's check is for the deployment that installs it", "detail": {}},
    {"id": "profile.mova-dreame.mova.broker", "ok": true, "outcome": "skip", "message": "device is not a host this deployment knows; the profile's check is for the deployment that installs it", "detail": {}}
  ]
}
```

`profiles.loaded` counts the valid profiles; an invalid file appears as a `fail` naming the file
and the schema reason. The shipped example declares a TCP check against the placeholder
`device:1883`, which deliberately cannot resolve, so preflight skips it instead of reporting a
false outage. For your own deployment, point your profile's `checks` entry at the real
`host:port` of the device's broker: a target that does not resolve is skipped, one that resolves
and refuses the connection is a `fail` with the declared message, and one that answers is a
`pass`. The full report is available without `only=profiles`; the valid groups are `catalog`,
`connectors`, `mqtt`, `cloudapi`, `certs`, `safety` and `profiles` (an unknown group answers
HTTP 400 with `unknown` and `valid_groups`).

## 5. Onboard: dry run first

Onboarding turns the profile into a device the rest of the hub can use. Without `publish=true`
it is entirely local: it registers the device and its safety rule in the catalog, derives the
Home Assistant entities from the profile's capabilities, builds the MQTT discovery payloads, and
returns them as a preview without touching a broker.

```sh
curl -s -X POST -H "X-API-Key: $RIDE_API_KEY" \
  "$BASE/api/ha/profiles/example-air-quality-station/onboard"
```

Observed response (abridged values):

```json
{
  "onboarded": true,
  "profile": {"id": "example-air-quality-station", "version": "1.0.0", "firmware_range": {"min": "1.0.0", "max": "3.9.9"}},
  "firmware": {"reported": null, "range": {"min": "1.0.0", "max": "3.9.9"}, "matches": null},
  "device": {
    "device_id": "example-air-quality-station",
    "name": "Generic air quality station",
    "model": "generic",
    "vendor": "",
    "protocol": "jsonmqtt-mqtt",
    "capabilities": ["air_quality_sensor", "cycle_history", "fan_speed_control", "mode_control", "power_monitoring", "temperature_control"],
    "state": {},
    "available": false,
    "profile_id": "example-air-quality-station",
    "has_command_handler": false
  },
  "entities": [
    {"entity_id": "example-air-quality-station_climate", "platform": "climate", "command_map": {"turn_on": "turn_on", "turn_off": "turn_off", "set_temperature": "set_temperature", "set_hvac_mode": "set_mode", "set_fan_mode": "set_fan_speed"}},
    {"entity_id": "example-air-quality-station_power", "platform": "sensor", "device_class": "power", "unit": "W"},
    {"entity_id": "example-air-quality-station_air_quality", "platform": "sensor"},
    {"entity_id": "example-air-quality-station_cycle", "platform": "event", "state_attributes": {"event_types": ["cycle_done"]}}
  ],
  "count": 4,
  "discovery": [
    {"topic": "homeassistant/climate/ride_the_api/example_air_quality_station_climate/config", "payload": {"unique_id": "ride_the_api_example-air-quality-station_climate", "name": "...", "device": {"identifiers": ["ride_the_api_example-air-quality-station"], "manufacturer": "Ride-the-API", "model": "generic", "via_device": "ride_the_api"}, "json_attributes_topic": "ride_the_api/example-air-quality-station_climate/attributes"}},
    {"topic": "homeassistant/sensor/ride_the_api/example_air_quality_station_power/config", "payload": {"..." : "..."}},
    {"topic": "homeassistant/sensor/ride_the_api/example_air_quality_station_air_quality/config", "payload": {"...": "..."}},
    {"topic": "homeassistant/event/ride_the_api/example_air_quality_station_cycle/config", "payload": {"...": "..."}}
  ],
  "discovery_count": 4,
  "published": null
}
```

Notes on that response:

- The four entities come from the profile's capabilities, not from code: a climate entity
  (commands `turn_on`, `turn_off`, `set_hvac_mode` mapped to the profile's `set_mode`,
  `set_fan_mode` mapped to `set_fan_speed`), two sensors (power in W, air quality) and a cycle
  `event` entity whose `event_types` is `["cycle_done"]` from the profile's `cycles.event_kind`.
- `has_command_handler` is `false` after onboarding alone. That is expected: the device is
  declared and read-only over HTTP until the connector starts and registers its handler. Commands
  before then answer `no_handler`, not a fake success. Re-onboarding later preserves an existing
  handler.
- Optional firmware review: `?firmware_version=1.4.2` fills `firmware` as
  `{"reported": "1.4.2", "range": {"min": "1.0.0", "max": "3.9.9"}, "matches": true}`;
  `?firmware_version=9.9.9` reports `"matches": false`. An out-of-range firmware is metadata for
  review and never refuses to load the profile. Without the parameter, `reported` and `matches`
  are `null`.
- Unknown profile: HTTP 404 `{"error": "unknown profile", "profile_id": "..."}`.
- Each discovery payload carries `unique_id`, `name`, the shared `device` block with identifier
  `ride_the_api_<device_id>`, and a read-only `json_attributes_topic`
  `ride_the_api/<entity_id>/attributes`. Discovery carries no `command_topic`: Home Assistant
  entities are read-only, and commands pass through the ride-the-api integration or the command
  endpoint below. See [Home Assistant integration](homeassistant-integration.md) for the
  integration itself.

## 6. Publish discovery to the broker

Add the broker under `homeassistant` in `config.yaml`. Credentials here are read literally (unlike
`connectors.jsonmqtt` passwords, `${VAR}` is **not** resolved for the broker — see the note
below):

```yaml
homeassistant:
  host: 192.168.1.10
  port: 1883                        # default
  username: user                    # optional
  password: "change-me"             # literal value; sent as-is to the broker
  discovery_prefix: homeassistant   # default
  node_id: ride_the_api             # default
```

The routes read `server.config_manager.config` live, so an edit made while the server is running
is picked up on reload without restarting (the connector itself still needs a restart, step 7).
If you would rather keep the broker password out of `config.yaml`, the `homeassistant` section does
not support `${ENV_VAR}` references today; configure the broker without credentials on a trusted
LAN or keep the file readable only by the hub's user.

Then onboard again, asking for publication:

```sh
curl -s -X POST -H "X-API-Key: $RIDE_API_KEY" \
  "$BASE/api/ha/profiles/example-air-quality-station/onboard?publish=true"
```

On success the JSON is the same as the dry run, with `"published": 4` (equal to
`discovery_count`). Payloads are published retained at QoS 0 under
`<discovery_prefix>/<platform>/<node_id>/<slug>/config`, so Home Assistant discovers them on its
next subscription. The route does not check `homeassistant.enabled`; it uses the broker fields
whenever `host` is set. Without a broker host the response is HTTP 409
`{"success": false, "error": "no MQTT broker configured under 'homeassistant'"}` and nothing is
onboarded. If the broker cannot be reached or rejects the publish the answer is HTTP 502
`{"success": false, "error": "MQTT discovery publish failed"}`; the broker host and credentials
stay in the server log and are never echoed. An unexpected server failure answers HTTP 500
`{"onboarded": false, "reason": "onboarding failed"}`.

You can review the discovery payloads for the whole catalog at any time without publishing:
`GET /api/ha/mqtt/discovery` returns `{"messages": [{"topic": "...", "payload": {...}}], "count": N}`.

## 7. Pair the connector with the profile

Add the device to `connectors.jsonmqtt` in `config.yaml` and restart the server. This example
mirrors the connector journey test, which runs against the shipped profile:

```yaml
connectors:
  jsonmqtt:
    enabled: true
    devices:
      - device_id: example-air-quality-station   # must equal the profile id
        host: 192.168.1.50
        port: 1883
        name: Generic air quality station
        model: generic
        vendor: ""
        username: user
        password: ${STATION_MQTT_PASSWORD}       # env var name, never the value
        profile_id: example-air-quality-station
        poll_interval: 60                        # also the get_properties refresh period
        mapping_file: /data/station-mapping.json # or inline "mapping:" below
```

`password` is resolved at startup: a `${VAR}` that is not set in the environment skips that
device with a warning naming the variable, never the value. The connector is not hot-reloaded —
restart the server after editing this section, installing a profile, or editing the mapping
file.

The mapping JSON has three tables: `properties` (`"<siid>.<piid>"` → property name),
`actions` (`"<siid>.<aiid>"` → action name) and `enums` (property name → `{wire number: meaning}`).
For the shipped example profile, the mapping used in the journey test is:

```json
{
  "properties": {
    "2.1": "power",
    "2.2": "mode",
    "2.3": "fan_speed",
    "2.4": "aqi",
    "2.7": "energy",
    "2.8": "status"
  },
  "actions": {"2.5": "reset_filter"},
  "enums": {
    "mode": {"0": "off", "1": "auto", "2": "cool"},
    "status": {"0": "idle", "1": "running", "2": "done", "3": "error"}
  }
}
```

The names in the mapping must be the names the profile expects: the profile's `state_map` maps
canonical keys to wire names (`"air_quality": "aqi"`), `commands` use handlers `set:<siid>:<piid>`
or an action name present in `actions` (e.g. `reset_filter` → `2.5`), and enum encoding uses
the property name (`mode` → `enums.mode`). Instead of `mapping_file`, a smaller overlay can be
written inline as `mapping:` with the same shape; when both are given the file wins on
conflicting keys. A missing file logs a warning and keeps the inline/empty mapping; an unreadable
or empty file logs a warning and keeps the inline mapping. Nothing crashes. See also
[JSON-over-MQTT mapping](jsonmqtt-mapping.md) and [connectors](connectors.md).

## 8. Verify the device is live

```sh
curl -s -H "X-API-Key: $RIDE_API_KEY" "$BASE/api/ha/connectors"
curl -s -H "X-API-Key: $RIDE_API_KEY" "$BASE/api/ha/devices/example-air-quality-station"
curl -s -H "X-API-Key: $RIDE_API_KEY" "$BASE/api/ha/devices/example-air-quality-station/entities"
```

- `GET /api/ha/connectors` returns `{"connectors": [{"name": "jsonmqtt", "kind": "native", "running": true, "devices": ["example-air-quality-station"], "last_error": null, "profile_id": "example-air-quality-station"}], "count": 1}` once the connector's thread is running. If the broker is unreachable, the device is still registered, `running` becomes `false`, and `last_error` names the failure (`could not connect to <host>:<port>: ...`). If `paho-mqtt` is missing, `last_error` says to install the `mqtt` extra.
- `GET /api/ha/devices/example-air-quality-station` returns the device (`device_id`, `name`, `model`, `vendor`, `protocol`, `capabilities`, `state`, `available`, `last_seen`, `profile_id`, `has_command_handler`, `entities`). With the connector registered, `has_command_handler` is `true`; `available` and `state` fill in as the device publishes. An unknown id answers 404 `{"error": "unknown device", "device_id": "..."}`.
- `GET /api/ha/devices/.../entities` returns `{"device_id": "...", "entities": [...], "count": 4}`. `GET /api/ha/devices` returns every catalog device with the same shape plus `entities`.

## 9. What the device must speak

These are the connector defaults; every key is configurable per device in `connectors.jsonmqtt`
if the device's dialect differs.

- **State topics**: the connector subscribes (QoS 1) to each channel in `state_channels`
  (default `status`, `props`, `properties_changed`, `event_occured`, `event`) using
  `topic_pattern` (default `/{channel}/{device_id}/{uid}/{model}/{region}/`). Placeholders with
  no configured value become MQTT single-level wildcards (`+`), so the journey test simulator
  publishes to the concrete topic `/status/example-air-quality-station/u/G1/r/`. Set `uid`,
  `model`, `region` in config, or supply an explicit `topic_pattern`/`command_topic`, to match
  the device's exact topic scheme.
- **Command topic**: `command_topic` if set, otherwise `command_topic_pattern` (default
  `/{channel}/{device_id}/`) with `channel=ctrl`, which is `/ctrl/example-air-quality-station/`
  for this profile.
- **Envelope**: by default outer key `data`, inner keys `id`, `method`, `params`. Request ids
  start at `1001` and increment. Methods are the first matching configured method: `get_properties`
  (or `get_prop`/`get`), `set_properties` (or `set_prop`/`set`), `action` (or `do_action`).
- **State push** from the device to a state topic:

  ```json
  {"data": {"id": 55, "method": "properties_changed", "params": [
    {"siid": 2, "piid": 2, "value": 2},
    {"siid": 2, "piid": 7, "value": 0.5},
    {"siid": 2, "piid": 8, "value": 1}
  ]}}
  ```

  Entries in `properties_changed` are resolved through the mapping (`2.2` → `mode`, enum `2` →
  `"cool"`) and then through the profile's `state_map` into canonical catalog state. A device
  that answers a `get_properties` request with a property list is absorbed the same way.
- **Set command** the hub sends for `set_mode = "cool"` (handler `set:2:2`):

  ```json
  {"data": {"id": 1001, "method": "set_properties", "params": [{"siid": 2, "piid": 2, "value": 2}]}}
  ```

  `set_fan_speed = 3` sends `[{"siid": 2, "piid": 3, "value": 3}]`; the exempt action
  `reset_filter` sends `{"data": {"id": 1003, "method": "action", "params": {"siid": 2, "aiid": 5, "in": []}}}`.
  Every `poll_interval` seconds the connector also sends `get_properties` with
  `[{"siid": 2, "piid": 1}, ...]` for every mapped property, when the mapping has properties.
- **Reply** on a state topic, matched to the request by `id`:

  ```json
  {"data": {"id": 1001, "result": {"code": 0}}}
  ```

  `code` is compared with `code_ok` (default `0`). A different code becomes `refused` with
  `the device refused <command> (code N)`; no reply within 10 seconds becomes `timeout` with
  `the device did not answer <command>`. The codes and reply keys are configurable
  (`code_ok`, `code_error`, `result_key`, `code_key`, `state_list_key`, ...).
- **Cycles**: with the profile's `cycles` block (`program_key: mode`, `outcome_key: status`,
  `energy_key: energy`, `event_kind: cycle_done`), a state with `status` in the running set
  (default `running`, `busy`, `active`, configurable via `cycle_running`) opens a cycle, and a
  later value such as `done` closes it: a cycle record with program, outcome, duration and energy
  is stored and a `cycle_done` event is emitted. Values are compared after enum decoding, so wire
  value `1` (`running`) starts and `2` (`done`) ends the cycle in the example.

## 10. Send a command

```sh
curl -s -X POST -H "X-API-Key: $RIDE_API_KEY" -H "Content-Type: application/json" \
  -d '{"command": "set_mode", "value": "cool"}' \
  "$BASE/api/ha/devices/example-air-quality-station/command"
```

Successful response (HTTP 200):

```json
{"success": true, "outcome": "ok", "message": "sent", "device_id": "example-air-quality-station"}
```

Every outcome has a status code and a stable `outcome` string; the HTTP status is 200 only for
`ok`, 404 only for `unknown_device`, and 409 for every other outcome:

| Situation | HTTP | `outcome` | `message` |
|---|---|---|---|
| Sent and accepted by the device | 200 | `ok` | `sent` |
| Unknown device id | 404 | `unknown_device` | `unknown device` |
| Onboarded profile with no connector handler yet | 409 | `no_handler` | `device has no command handler` |
| Connector registered but broker/device not connected | 409 | `offline` | `the device is not connected` |
| Declared safety rule rejects the value | 409 | `refused` | e.g. `'value'='heat' not in ['auto', 'cool', 'off']` or `'value'=9 outside [0.0, 4.0]` |
| Device answered with a non-ok result code | 409 | `refused` | `the device refused <command> (code N)` |
| No reply within 10 seconds | 409 | `timeout` | `the device did not answer <command>` |
| Connected, but the profile/device does not know this command | 409 | `not_supported` | `<command> is not supported by this device` |
| Transport error (broker/device write failed) | 409 | `error` | the transport exception text for the `jsonmqtt` connector; an unexpected handler crash answers `command failed` |

Details worth knowing:

- The safety rule derived from the profile is applied **before** the handler and before the
  connection check. So `set_mode` with `heat` or `set_fan_speed` with `9` is `refused` even when
  the device is offline, and never reaches the wire. `set_mode` and `set_fan_speed` are
  `deferrable`; `turn_on`, `turn_off` and `reset_filter` are `exempt` from quiet hours and
  inhibit. See [device profiles](device-profiles.md) for the safety fields.
- Requests with an empty body or missing `command` answer HTTP 400
  `{"success": false, "error": "no command"}`. A malformed `defer_until` answers HTTP 400
  `{"success": false, "error": "defer_until must be ISO 8601"}`; when present, quiet hours and
  inhibit are judged at that scheduled moment.
- Add an optional `request_id` to make a retry safe: repeating the same id for the same device
  within the dedup window returns the cached response with `"duplicate": true` instead of sending
  the command twice.

## 11. Read cycles and events

```sh
curl -s -H "X-API-Key: $RIDE_API_KEY" \
  "$BASE/api/ha/devices/example-air-quality-station/cycles?limit=50"
curl -s -H "X-API-Key: $RIDE_API_KEY" "$BASE/api/ha/events?limit=20"
```

The cycle endpoint returns `{"device_id": "...", "cycles": [...]}` (newest last, empty list if
nothing has finished; unknown device is 404 `{"error": "unknown device"}`). The events endpoint
returns `{"events": [...]}`; after a running program finishes it includes the `cycle_done` event
emitted with the stored record. These are derived entirely from the profile's `cycles` block and
the decoded state — no per-vendor code.

## Verified, and what is still open

The path above is exercised automatically by:

```sh
python -m pytest tests/test_jsonmqtt_connector.py tests/test_onboarding.py -q
```

In particular `tests/test_jsonmqtt_connector.py::test_full_journey_against_an_embedded_broker`
runs the whole flow against a real embedded MQTT broker (`amqtt` on localhost), a paho simulator
playing the device, and the real `JsonMqttConnector` with the shipped profile. It asserts the
exact wire commands (`set_mode cool`, `set_fan_speed 3`, `reset_filter` action), that the
out-of-rule values are refused, that the catalog state reads `mode == "cool"` after the device's
push, and that one cycle is recorded. Companion tests cover installing the shipped profile through
the API and loading it with no code change, resolving the `${VAR}` password and pairing the
device with the installed profile, an exempt command without a value reaching the property as
`null`, the onboarding response shape and errors, and discovery publish 409/502 behaviour.

What is **not** yet verified: this connector and profile onboarding on **real hardware**. There
is no dated run against a physical device, no live-use evidence and no real-device confirmation of
topic scheme, firmware behaviour or retry/reboot handling. The evidence today is an embedded
broker and simulated devices; treat a new physical target as partially independent until a dated
entry in [verification](verification.md) records a real run with commands and observed outcomes.
`docs/verification.md` keeps that gap explicitly listed under "Still not verified".

## References

- [Device profiles](device-profiles.md) — schema, installation and the profile directories
- [Connectors](connectors.md) — what a connector is and the `jsonmqtt` dialect
- [JSON-over-MQTT mapping](jsonmqtt-mapping.md) — mapping `siid`/`piid` vocabulary without code
- [Home Assistant integration](homeassistant-integration.md) — consume discovery and send commands from Home Assistant
- [Verification](verification.md) — what has been proved end to end and what is still open
- [API](api.md) — the other endpoints used above
