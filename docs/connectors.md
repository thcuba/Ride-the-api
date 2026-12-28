# Connectors: devices that expect to be called

Ride-the-API was born doing one thing: replacing a vendor's cloud, so the device talks to us. Some
devices work the other way round — they sit on the local network, listening, and expect to be talked
to. Both end up in the same place: the [device catalog](api.md), with standard capabilities, so
anything downstream (Home Assistant, a script, a future consumer) does not care which kind it is.

```
   cloud-replacement (device → us)          connector (us → device)
   ───────────────────────────────          ──────────────────────
   DNS interception                         Midea on 6445, encrypted V3
   TLS frontend                             Home Assistant entities, borrowed
   device responder                         any family you add
                    ↘                      ↙
                  core/device_catalog.py
                            ↓
                  /api/ha/devices · /api/ha/events
```

## Two kinds, and the code says which

- **native** — we speak the device's protocol ourselves. No dependency on anything else, but every
  protocol has to be implemented *and verified on the device*.
- **borrowed** — something else already speaks it (an existing Home Assistant integration), and we
  import what it knows. Less control, works today for families whose protocol is not ours.

`ConnectorKind` records which one a connector is. A test that passes against a fake is not a device
that works, and the code should not pretend otherwise.

## Secrets never live in this repository

The configuration holds a **pointer** to a secret, never the secret:

```yaml
connectors:
  midea:
    enabled: true
    devices:
      - device_id: 152732935481234
        ip: 192.168.178.50
        name: Soggiorno
        token: ${MIDEA_TOKEN}     # env var, not the value
        key: ${MIDEA_KEY}
```

Set them in the environment that runs the service (a systemd `Environment=`, a `.env` beside the
config, a container env). Anyone who clones this repository puts their own keys in, and the file
stays identical.

Two consequences that are deliberate:

- a reference with nothing behind it **skips that device with a named error**, instead of becoming
  the literal string `${MIDEA_TOKEN}` and failing later as a mysterious login error;
- the error message names the variable, never the value. `GET /api/ha/connectors` returns
  `name`, `kind`, `running`, `devices`, `last_error` — no credentials, by construction.

## Find the devices before configuring them

```sh
curl -s -H "X-API-Key: $RIDE_API_KEY" http://ride-the-api.local:8911/api/ha/discover
curl -s -H "X-API-Key: $RIDE_API_KEY" \
  "http://ride-the-api.local:8911/api/ha/discover?subnet=192.168.178.0/24"
```

Without a subnet it uses only broadcast (Midea devices announce themselves on UDP 6445). With a
subnet it also probes the ports this project understands (6445 Midea, 56800 Haier, 19974 MOVA,
19973 Dreame), bounded to 1024 hosts so a `/16` cannot turn into a coffee break.

A discovery result carries identity, not credentials: what answered, on which host and port, and
what it will need next.

## Write a connector

A connector is small on purpose. Register it and it is picked up — **the core never learns its
name**:

```python
from typing import Any

from pydantic import BaseModel

from core.connectors.base import ConnectorBase, ConnectorKind
from core.connectors.registry import register_connector
from core.device_catalog import CommandOutcome, get_catalog


class AcmeConfig(BaseModel):
    """The connector's own ``connectors.acme`` section: validated where it is consumed."""

    enabled: bool = False


class AcmeConnector(ConnectorBase):
    kind = ConnectorKind.NATIVE

    def _run(self) -> None:
        get_catalog().upsert(
            "acme-1",
            name="Acme",
            protocol="acme-lan",
            capabilities=["mode_control"],
            command_handler=self._command,
        )
        self._record("acme-1")

    def _command(self, command, value):
        if command != "power_on":
            return CommandOutcome.NOT_SUPPORTED, f"{command} is not supported"
        return CommandOutcome.OK, "sent"


@register_connector("acme")
def _from_config(section: Any) -> AcmeConnector | None:
    """``section`` is the raw ``connectors.acme`` section; return None when not configured."""
    parsed = AcmeConfig.model_validate(section)
    return AcmeConnector() if parsed.enabled else None
```

Then in configuration:

```yaml
connectors:
  acme:
    enabled: true
```

`ConnectorsConfig` accepts sections it does not know (`extra="allow"`) and keeps them as raw
dicts, so a connector package installed with pip brings its own configuration shape. The engine
defines no vendor schema in `core/config.py`: each connector owns a pydantic model next to its
factory and validates its section with `model_validate`. A section that fails validation is
logged and skipped by `build_from` without stopping the other connectors. The built-in
connectors follow the same rule (`core/connectors/midea.py`, `mova.py`, `homeassistant.py`,
`jsonmqtt.py`).

### As a separate package

No fork, no patch:

```toml
[project.entry-points."ride_the_api.connectors"]
acme = "ride_the_api_acme:factory"
```

The entry point is loaded at startup. If it raises, it is logged and skipped: someone else's broken
package must not stop your devices from starting.

### What a connector owes

- **install a command handler**, and report *why* a command failed — `offline`, `not_supported`,
  `timeout`, `refused`. With a bare `False` an automation cannot decide whether to retry.
- **translate the vocabulary**: `mode: 2` is the vendor's word for cooling, not ours.
- **never raise out of a background thread**: use `ConnectorBase._guarded_run`, and put the error in
  `report()` where it can be read at 22:00.
- **keep secrets out of logs, reports and state**.
- **say which profile it is serving**, if any: `ConnectorBase(name, profile_id=...)` puts it in
  `report()`, so "which device is this?" is answerable from `/api/ha/connectors` instead of from the
  configuration file. See [device profiles](device-profiles.md).

## What ships today

| Connector | Kind | What it does | Status |
|---|---|---|---|
| `midea` | native | Midea M-Smart on 6445, encrypted V3, via [`midea-local`](https://github.com/rokam/midea-local) (MIT) | Wired and unit-tested; **not yet verified on a real appliance** |
| `homeassistant` | borrowed | Imports appliances from an existing Home Assistant integration (Haier via `haismart`, anything else) | Wired and unit-tested against a fake Home Assistant |
| `mova` | native | MOVA and Dreame robot vacuums, spoken to directly on their own MQTT broker (19974 / 19973) | Wired and unit-tested against a fake broker; **not yet verified on a real robot** |
| `jsonmqtt` | native | Generic JSON-over-MQTT devices described by a profile (property writes, actions, state, cycles, polling) | Wired and unit-tested against a fake client and an embedded broker; **not yet verified on real hardware** |

Report the result when you try one on real hardware — including when it fails. A connector that
claims more than it has been shown to do is worse than an honest gap.

## Generic JSON-over-MQTT devices

Many LAN devices speak a small JSON dialect over MQTT: a state topic they publish to, a command
topic they take writes on, and a request/reply envelope around property get/set and action calls.
`jsonmqtt` is the connector for all of them. There is no per-model code: the device is described by
a profile, and the profile supplies the state map, the command handlers, the cycle fields and the
checks. The same connector serves any number of devices, each paired with its own profile.

```yaml
connectors:
  jsonmqtt:
    enabled: true
    devices:
      - device_id: station-1
        host: 192.168.1.50
        port: 1883
        model: G1
        vendor: ""
        name: Station
        username: user
        password: ${STATION_MQTT_PASSWORD} # env var, not the value
        profile_id: example-air-quality-station
        poll_interval: 60
        mapping_file: /data/station-mapping.json # optional overlay
```

The connector needs the `mqtt` extra (`paho-mqtt`); without it the device is reported with that
message and nothing else breaks. Secrets are `${VAR}` references resolved at startup; a missing
variable skips the device with a warning that names the variable, never the value.

How a profile drives it:

- **Topics** ? the state subscription pattern defaults to `/{channel}/{device_id}/{uid}/{model}/{region}/`
  across the `status`, `props`, `properties_changed`, `event_occured` and `event` channels. The
  command topic comes from `command_topic_pattern` in the profile or the mapping overlay, or the
  default `/ctrl/{device_id}/`.
- **State** ? payload entries are translated through the profile's `state_map` (`air_quality` reads
  `aqi`, which is not a canonical key on its own). Without a profile only canonical keys pass
  through unchanged.
- **Commands** ? a handler of the form `set:<siid>:<piid>` writes the property through the
  device's set method (`set_properties` by default) with enum values encoded via the mapping;
  any other handler is looked up in the mapping's `actions` table and sent as the device's action
  method (`action` by default) with the input list. Replies are matched by request id; a non-zero
  result code is `refused`, a missing reply is `timeout`.
- **Cycles** ? when the profile declares `cycles`, a running program that finishes records a cycle
  with its duration and energy.

The shipped example is `core/device_profiles/example-air-quality-station.json`: a vendor-neutral
station with power, mode, fan speed, air quality, energy and cycle history. It is installed in the
installed profiles directory and paired with the device by `profile_id`. Like the other connectors,
this one is unit-tested against a fake client and an embedded broker but **not yet verified on real
hardware**; `docs/verification.md` tracks what is still open. The step-by-step path from a profile
to a working device is [generic onboarding](generic-onboarding.md).

## The MOVA/Dreame robot

A robot of this family keeps the broker name it learned when it was paired with the vendor app, and
it keeps talking to it. Point that name at us and the robot connects here, publishes its state on
`/status/<DID>/...` and takes commands on `/ctrl/<DID>/`. No cloud, no account, no polling: the
robot pushes.

```yaml
connectors:
  mova:
    enabled: true
    devices:
      - device_id: robot-cucina
        did: 12345                 # the robot's own id, as it appears in its topics
        host: 192.168.178.60
        port: 19974                # 19973 for a Dreame
        name: Cucina
        model: L10s
        vendor: MOVA
        username: user
        password: ${MOVA_PASSWORD} # env var, not the value
        ca_file: /data/mova-ca.pem # the chain the robot accepts; see below
        profile_id: mova-dreame
        poll_interval: 60
```

Three things are worth knowing before you configure one:

- **the robot pins a private vendor root CA.** The chain it accepts is the deployment's to supply,
  and this repository ships none. Without `ca_file` the connector does not verify the certificate:
  the robot is on the LAN, and refusing to connect would be worse than connecting to the wrong
  robot. Supply the chain if you can.
- **`paho-mqtt` is an extra**, not a base dependency: `pip install 'ride-the-api[mqtt]'`. Without it
  the connector reports `paho-mqtt is not installed` in `report()` instead of failing at import.
- **the profile is what makes the robot a device.** `core/device_profiles/mova-dreame.json` declares
  its capabilities, its state map, its commands and its cycle spec; see
  [device profiles](device-profiles.md). Without a profile the connector still works, using the
  built-in tables, but it records no cycle history and cannot write properties.

The robot's own vocabulary (`siid`/`piid`/`aiid`) is reproduced as data in `core/connectors/mova.py`
and credited in `THIRD_PARTY_NOTICES.md`.

### Capture into the learning buffer

Commands sent through the Home Assistant bridge, the vendor cloud relay, and the MOVA/Dreame
connector can all feed the learning buffer. These are exchanges initiated by Ride-the-API or its
consumers, not proxied cloud traffic. The orchestrator stores each accepted exchange as a
correlated pair on that device, with the raw MQTT protocol, method, and reply body. Refused replies
(`code != 0`) are kept as status `400`, accepted and verdict-less replies as `200`. Per-device
match-rate counters are left untouched, and a device in `passthrough` mode is not captured.

- **Only confirmed exchanges count.** A request is eligible only after the broker accepts its QoS 1
  publish. A refused publish, timeout, transport error, offline or unsupported command, or
  unsolicited state push is never buffered. A refusal also cancels any reply that arrived while the
  publish was being acknowledged.
- **Replies must match exactly.** Capture requires both the device's reply topic and the exact typed
  request ID; a message on another topic or with a different ID, including a late reply to a failed
  or finished request, cannot complete an exchange. Home Assistant and the cloud relay share
  correlation for the same device, so overlapping delivery of the same reply is deduplicated while
  genuinely distinct replies remain distinct. Each exchange is claimed at most once.
- **Capture never breaks a command.** Network threads only reserve, confirm, or resolve metadata;
  one daemon worker writes accepted exchanges to the database on the application loop. The queue is
  bounded, and when full it drops exchanges with a sanitized warning instead of growing or blocking
  device traffic.
- **Secrets are redacted before persistence.** Request and response copies pass through the same
  credential redaction as proxy captures before entering the buffer or the session cache; the raw
  reply returned to the device or caller is not modified. Capture warnings and error reporting carry
  no payloads or credentials.
- **Each device has its own buffer and pipeline.** Live occupancy shows up in device stats
  (`current_buffer_size_bytes`) and in the `ride_api_buffer_size_bytes` gauge, and survives a
  buffer backend switch between `disk` and `memory`.
- **Lifecycle ownership is isolated.** Stopping or detaching one producer clears only its pending
  correlation and does not disable the shared sink for other producers. A connector that fails to
  start is removed without closing shared capture. On shutdown, producers stop and detach, then the
  bridge drains accepted exchanges while the application loop and database are still available.

Automated unit and integration tests cover these paths against fake brokers and clients for Home
Assistant, the cloud relay, MOVA and connector lifecycle handling. No end-to-end verification on
real robot, Home Assistant OS, or Raspberry Pi hardware has been performed for this capture path,
so do not treat the tests as evidence that a particular deployment has already filled its buffer.
