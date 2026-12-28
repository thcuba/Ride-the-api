# Device profiles: a device described, not coded

A connector knows how to *talk* to a family of devices. A profile says what one device *is*: which
capabilities it has, which of its own words mean which canonical state, which commands it accepts,
which of those may be held, and what a finished work cycle looks like.

The point is that adding a device should not mean editing Python. A profile is a JSON file in
`core/device_profiles/`, and the same file works for the shipped connectors, for a connector
installed as a separate package, and for a device nobody has written a connector for yet.

```
core/device_profiles/mova-dreame.json
        │
        ├── capabilities ──→ core/entity_model.py ──→ Home Assistant entities
        ├── state_map    ──→ canonical state      ──→ /api/ha/devices
        ├── commands     ──→ safety rules        ──→ the gate before every command
        ├── cycles       ──→ cycle history       ──→ /api/ha/devices/{id}/cycles
        └── checks       ──→ preflight           ──→ /api/ha/preflight
```

## The shape

```json
{
  "id": "mova-dreame",
  "version": "1.0.0",
  "name": "MOVA / Dreame robot vacuum",
  "vendor": "MOVA",
  "model": "generic",
  "connector": "mova",
  "protocol": "mova-mqtt",
  "capabilities": ["vacuum", "mop", "dock_control", "cycle_history"],
  "state_map": { "power": "state", "battery": "battery_level" },
  "commands": {
    "start": { "handler": "start", "exempt": true },
    "set_mode": {
      "handler": "set:4:23",
      "deferrable": true,
      "safety": { "choices": { "value": ["sweep", "mop"] } }
    }
  },
  "cycles": { "program_key": "mode", "outcome_key": "status", "energy_key": "energy" },
  "checks": [{ "id": "mova.broker", "kind": "tcp", "target": "robot:19974" }]
}
```

Every field is validated, and unknown fields are an error rather than a silent no-op: a profile
with a typo is a device that quietly does not work, and the preflight is supposed to catch exactly
that.

### `id`, `version`, `firmware_range`

- **`id`** is required, unique, and cannot contain whitespace. It names the device in the catalog
  and in `/api/ha/profiles/{id}`.
- **`version`** is required: a profile is data that gets reviewed and installed, and two copies of
  the same `id` must be distinguishable. Plain labels (`1`, `1.0`, `2.1`) are accepted; a version
  still has to be replaced by an explicit reviewed install (see "Where profiles live").
- **`firmware_range`** is optional and declares the firmware versions the profile was written for:
  `{"min": "1.0.0", "max": "1.9.9"}`. Both bounds are inclusive, each is optional, but at least one
  must be present. Bounds are dotted numeric versions compared numerically (`1.10` is newer than
  `1.9`). A firmware reported by a device that is outside the range — or not a dotted numeric
  version — does not match; the profile still loads, because reporting the mismatch is the job of
  the reviewer and of the onboarding result, not of the loader. Onboarding
  (`POST /api/ha/profiles/{id}/onboard?firmware_version=1.4.2`) returns
  `firmware: {"reported": ..., "range": {...}, "matches": true|false|null}`; `matches` is `null`
  when no version was supplied or the profile declares no range.

### `capabilities`

The same vocabulary the rest of the project uses (`DeviceCapability`). A profile cannot invent a
capability, because a capability nobody implements is an entity that does nothing.

### `state_map`

`canonical key → the device's own name for it`. The canonical keys are the ones in
`CANONICAL_STATE_KEYS` (`power`, `battery`, `status`, `mode`, `energy`, ...). A key that is not
canonical is rejected: the whole point is that downstream consumers never learn a vendor's
vocabulary.

### `commands`

`canonical command → what the transport should do`. `handler` is a name the connector knows; a
profile never contains code. Three flags matter:

- **`exempt`** — this command is never held by quiet hours or an inhibit flag. Stop, pause and dock
  belong here: a safety mechanism that can prevent a stop is not a safety mechanism.
- **`deferrable`** — the command may be scheduled for later (`defer_until` on
  `POST /api/ha/devices/{id}/command`).
- **`safety`** — a declarative rule (`core/safety.py`): allowed keys, required keys, ranges,
  choices, forbidden values, maximum depth.

The catalog's gate is one rule per device, so `DeviceProfile.combined_rule()` produces one
device-wide rule that keeps the device-level concerns (quiet hours, inhibit flag, the exempt set)
and dispatches parameter checks to the per-command rule named by the command being validated. The
exempt set is the union of every command's `exempt` flag plus the built-in `DEFAULT_EXEMPT`, and a
command marked `exempt: true` without its own `safety` block is exempt too.

### `cycles`

Which canonical fields describe a work cycle. Nothing is inferred from field names: a profile that
does not say `outcome_key` records no history, because guessing which field means "done" is how a
history fills with noise.

### `checks`

The neutral checks the preflight already knows — `tcp`, `http`, `cert`. A profile cannot introduce
a new kind, for the same reason it cannot introduce a capability. A `tcp` target is `host:port`; a
`cert` target is a path.

A `tcp` target names a host that only the deployment knows, so the preflight distinguishes two
outcomes that look alike: a host that does not resolve is a `skip` (the profile is written for
somewhere else), a host that resolves and refuses is a `fail` (something is actually wrong). The
shipped `mova-dreame` profile says `robot:19974` for exactly this reason — it is a placeholder, and
saying so is more useful than a red light in every installation but one.

## Using one

```sh
# what is installed
curl -s -H "X-API-Key: $RIDE_API_KEY" http://ride-the-api.local:8911/api/ha/profiles

# one profile, in full
curl -s -H "X-API-Key: $RIDE_API_KEY" http://ride-the-api.local:8911/api/ha/profiles/mova-dreame

# check a profile before you install it
curl -s -X POST -H "X-API-Key: $RIDE_API_KEY" -H "Content-Type: application/json" \
  -d @my-device.json http://ride-the-api.local:8911/api/ha/profiles/validate

# onboard an installed profile: catalog + entities + discovery preview, no broker involved
curl -s -X POST -H "X-API-Key: $RIDE_API_KEY" \
  http://ride-the-api.local:8911/api/ha/profiles/mova-dreame/onboard

# the same, also publishing the discovery payloads to the configured MQTT broker
curl -s -X POST -H "X-API-Key: $RIDE_API_KEY" \
  "http://ride-the-api.local:8911/api/ha/profiles/mova-dreame/onboard?publish=true&firmware_version=1.4.2"
```

Onboarding is the step that turns a reviewed profile into a device the hub can use: the catalog
registers the device (and its declared safety rule), the entity model derives the Home Assistant
entities from the profile's capabilities, and the MQTT discovery payloads are built from those
entities. Without `publish=true` nothing leaves the process — the response is the preview. An
existing command handler on the same device is preserved, so re-onboarding never turns a
commandable device read-only; with no handler the device still exists and its commands answer
`no_handler`.

`validate` answers with the parsed profile or with the reason it was rejected, and never writes
anything. A rejected profile comes back as HTTP 422 with `reason` plus an `errors` list — one entry
per bad field, with `field`, `message` and `type` — so the caller knows what to fix without reading
a validator's traceback. A failure that is *ours* (not a validation error) is answered with
`"reason": "profile validation failed"`, and the detail stays in the server log. A profile that fails
validation is also reported by the preflight, with the file name and the reason, because a device
that silently does not exist is the failure this whole mechanism is meant to prevent.

## Where profiles live

There are two directories:

- **Shipped profiles** — `core/device_profiles/` in a source checkout, and the same path inside the
  frozen bundle (`packaging/rta.spec` ships the directory). It is read-only once packaged.
- **Installed profiles** — `<device_db_dir>/../profiles` (by default `./ridebase/profiles`), the
  writable directory next to the device databases. `POST /api/ha/profiles` validates the body as a
  profile and writes it there as `<id>.json` (atomically, replacing an earlier installed file for
  the same id). Only the profile you send is installed: a body field such as `url` is refused by
  the schema, and nothing is ever downloaded or fetched automatically.

`load_profiles()` reads every `*.json` in both directories; an installed profile replaces a shipped
one with the same `id`, so a reviewed newer version of a shipped profile can be installed without
touching the bundle. A missing directory is not an error, it is simply no profiles. The preflight
(`/api/ha/preflight?only=profiles`) reports both directories together.

A profile is loaded by id, so a connector that serves several devices can be told which one to use:

```yaml
connectors:
  mova:
    devices:
      - device_id: robot-cucina
        profile_id: mova-dreame
```

## Adding a device

1. Write the JSON, or seed it from observed traffic with `POST /api/ha/profiles/draft`
   (`{"meta": {...}, "mapping": {...}, "samples": [...], "use_llm": false}`; returns a proposal
   and writes nothing). Start from the closest existing profile; give it an `id` and a `version`.
2. `POST /api/ha/profiles/validate` until it is accepted.
3. Install it with `POST /api/ha/profiles` (body: the profile JSON), or drop it in
   `core/device_profiles/` for a shipped profile.
4. `GET /api/ha/preflight?only=profiles` — it should be counted, and its checks should run.
5. `POST /api/ha/profiles/{id}/onboard` — the device enters the catalog with its entities and
   discovery payloads; add `?publish=true` to send the discovery to the configured broker.
6. Point a connector at it with `profile_id` (or attach a handler through the connector) if the
   device needs to accept commands.

If the device speaks JSON over MQTT in the dialect described in [connectors](connectors.md), no
new code is needed at all: the
`jsonmqtt` connector reads any profile through `profile_id`, and the shipped generic example works
with a `connectors.jsonmqtt` configuration alone (see [connectors](connectors.md)). The full
walkthrough — validate, install, preflight, onboard, publish discovery and send commands — is
[generic onboarding](generic-onboarding.md).

If the device's protocol is not one of the shipped connectors, that is the one part that still
needs code: a connector, registered under its own name. The profile then describes the device, and
the connector only has to translate.
