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
subnet it also probes the ports this project understands (6445 Midea, 56800 Haier), bounded to 1024
hosts so a `/16` cannot turn into a coffee break.

A discovery result carries identity, not credentials: what answered, on which host and port, and
what it will need next.

## Write a connector

A connector is small on purpose. Register it and it is picked up — **the core never learns its
name**:

```python
from core.connectors.base import ConnectorBase, ConnectorKind
from core.connectors.registry import register_connector
from core.device_catalog import CommandOutcome, get_catalog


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
def _from_config(section):
    """``section`` is ``connectors.acme`` from the YAML; return None when not configured."""
    return AcmeConnector() if getattr(section, "enabled", False) else None
```

Then in configuration:

```yaml
connectors:
  acme:
    enabled: true
```

`ConnectorsConfig` accepts sections it does not know (`extra="allow"`), so a connector package
installed with pip brings its own configuration shape.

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

## What ships today

| Connector | Kind | What it does | Status |
|---|---|---|---|
| `midea` | native | Midea M-Smart on 6445, encrypted V3, via [`midea-local`](https://github.com/rokam/midea-local) (MIT) | Wired and unit-tested; **not yet verified on a real appliance** |
| `homeassistant` | borrowed | Imports appliances from an existing Home Assistant integration (Haier via `haismart`, anything else) | Wired and unit-tested against a fake Home Assistant |

Report the result when you try one on real hardware — including when it fails. A connector that
claims more than it has been shown to do is worse than an honest gap.
