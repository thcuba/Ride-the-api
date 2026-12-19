# Ride-the-API — Home Assistant OS add-on

Runs Ride-the-API as a Home Assistant add-on so the hub lives next to Home
Assistant and can be reached over the local network.

## Install

1. In Home Assistant: **Settings → Add-ons → Add-on store → ⋮ → Repositories**
2. Add `https://github.com/thcuba/Ride-the-api`
3. Install **Ride-the-API** from the store, then start it.

The repository metadata (`repository.yaml`) sits at the repository root because
Supervisor only reads it there; the add-on icon (`icon.png`) lives beside
`config.yaml` because Supervisor resolves it from the app folder.

The add-on uses `host_network: true` because it has to bind the proxy port and,
optionally, DNS. It is exposed in the sidebar through ingress on port 8911.

## Options

| Option | Default | Meaning |
| --- | --- | --- |
| `log_level` | `info` | `debug`, `info`, `warning`, `error` |
| `proxy_port` | `8911` | Port the REST API and proxy listen on |
| `dns_enabled` | `false` | Enable the DNS interception listener |
| `mqtt_discovery` | `false` | Publish Home Assistant MQTT discovery payloads |
| `mqtt_host` | `core-mosquitto` | MQTT broker host |
| `mqtt_port` | `1883` | MQTT broker port |
| `mqtt_username` / `mqtt_password` | empty | Broker credentials |
| `discovery_prefix` | `homeassistant` | HA discovery prefix |
| `quiet_hours` | empty | `HH:MM-HH:MM` window in which no device is started |
| `inhibit_topic` | empty | MQTT topic that, when truthy, holds every non-exempt command |

`mqtt_host` defaults to `core-mosquitto`, the broker the Mosquitto add-on
provides, so turning `mqtt_discovery` on is usually the only step needed.

`quiet_hours` and `inhibit_topic` are the two ways to say "not now" without
turning the device off. A window that wraps midnight (`22:00-07:00`) is the
normal case. Stop and pause are never held, and the window is judged at the
moment a delayed command would actually run, not when it was requested: a
command accepted at 21:59 does not fire at 22:01.

## Preflight

At every start the add-on runs `python3 -m core.preflight` and logs the verdict.
It checks the catalog, the connectors, the MQTT broker, the vendor API, every
imported certificate (expiry, key match, key permissions), the declarative
safety rules and the installed device profiles. It never blocks the boot: a
device that works is worth more than a device refused because a certificate is
about to expire.

The same report is available while the add-on runs:

```bash
curl -s localhost:8911/api/ha/preflight | jq
curl -s 'localhost:8911/api/ha/preflight?only=certs,mqtt' | jq
```

A result is `pass`, `warn`, `fail` or `skip`, and no result ever contains a
credential: a check may compare a token, but it reports only whether it works.

## Three ways to get entities into Home Assistant

- **MQTT discovery** (`mqtt_discovery: true`) — no custom component needed. The
  hub publishes one retained discovery payload per entity, generated from each
  device's capabilities. `GET /api/ha/mqtt/discovery` shows the payloads without
  publishing anything.
- **Custom integration** — install `custom_components/ride_the_api` (see the
  repository README). It polls the REST API and gives you the full entity set,
  including platforms MQTT discovery cannot express as cleanly.
- **The add-on itself** — this file. It is the hub, running inside HAOS.

All three read the same capability-driven entity model (`core/entity_model.py`),
so a device shows up the same way whichever you pick.

## Notes

- The add-on does not ship any vendor adapter. Adapters live in `adapters/<name>/`
  and are discovered at startup; without one the hub runs but reports no devices.
- `boot: manual` is intentional: the proxy changes how devices reach their
  vendor cloud, so it should not start silently after a reboot.
- The options above are merged into `config/config.yaml` at start-up, because
  that file is the only configuration source Ride-the-API reads. Editing the
  add-on options is therefore the same as editing that file.
