# Ride-the-API — Home Assistant OS add-on

Runs Ride-the-API as a Home Assistant add-on so the hub lives next to Home
Assistant and can be reached over the local network.

## Install

1. In Home Assistant: **Settings → Add-ons → Add-on store → ⋮ → Repositories**
2. Add `https://github.com/thcuba/Ride-the-api`
3. Install **Ride-the-API** from the store, then start it.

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

`mqtt_host` defaults to `core-mosquitto`, the broker the Mosquitto add-on
provides, so turning `mqtt_discovery` on is usually the only step needed.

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
