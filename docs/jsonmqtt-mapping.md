# JSON-over-MQTT adapter: the mapping file

The `jsonmqtt` adapter carries the mechanism and none of the vocabulary. Everything a specific
device needs — how its topic is laid out, how its envelope wraps a call, what `siid`/`piid`
pairs mean — arrives as configuration. This page documents that configuration and how to fill
it in for a device.

Keeping the vocabulary out of the repository is deliberate: an identifier map is vendor data,
often extracted from a device you own or from a published table with its own licence, and it
must be editable without touching Python.

## Where the file goes

Anywhere the process can read, outside the repository. A deployment that keeps its material in
`config/` can use `config/mappings/<device>.json`; a container may mount it read-only. The path
is what `mapping_file` points at, so nothing insists on a location.

```yaml
# config/config.yaml (excerpt)
vendors:
  my-appliance:
    adapter:
      extra:
        topic_pattern: "/{channel}/{device_id}/{uid}/{model}/{region}/"
        result_topic_pattern: "/{channel}/{device_id}/{uid}/{model}/{region}/"
        hostnames: ["*.iot.example.com"]
        mapping_file: "/config/mappings/my-appliance.json"
```

`hostnames` is what the DNS layer resolves towards this instance, so a device that dials its
cloud lands here. `topic_pattern` and `result_topic_pattern` are patterns with
`{placeholders}`; placeholders take one topic segment each, literal segments must match
exactly, and extra or missing slashes are absorbed.

## The file

```json
{
  "properties": {
    "2.1": "power",
    "2.2": "mode",
    "3.1": "temperature",
    "4.1": "fan_speed"
  },
  "actions": {
    "2.5": "start",
    "2.6": "stop"
  },
  "enums": {
    "mode": { "0": "off", "1": "auto", "2": "cool" }
  }
}
```

- `properties` — `"<siid>.<piid>"` to a name. The name is what appears in `DeviceState.vendor_data`,
  in logs and in the reply the adapter builds.
- `actions` — `"<siid>.<aiid>"` to an action name. Names `start`, `resume`, `stop`, `pause`,
  `reboot` and `factory_reset` map onto standard `CommandType` values; anything else stays
  `UNKNOWN` on purpose, because guessing a command type is how a proxy sends the wrong thing
  confidently.
- `enums` — per-name vocabulary. Values are decoded on the way in (`2` → `"cool"`) and encoded
  back on the way out, so a reply to the device carries the wire value again.

Three behaviours worth knowing:

- an unmapped identifier is kept as `"<siid>.<piid>"`, so nothing is silently dropped;
- a missing or unreadable `mapping_file` logs a warning and leaves names unresolved, rather than
  taking a working installation down for a readability problem;
- an inline `mapping` dict and a `mapping_file` are merged, with the file winning, so a shared
  base map can be extended per model.

## How to obtain the identifiers

Three sources, in order of reliability:

1. **The device itself.** Once the front is up and the device talks to us, its state channels
   publish items carrying `siid`, `piid` and `value`. Watching them (debug log, or the
   observation layer) yields exactly the pairs the device uses — no guessing, and it covers
   properties no published table lists.
2. **The vendor app's traffic.** The app asks the same properties it displays; a captured call
   shows the pairs it believes in.
3. **Published tables.** For the Dreame/MOVA family, `Tasshack/dreame-vacuum` ships
   `DreameVacuumPropertyMapping` and `DreameVacuumActionMapping` in `types.py` under the MIT
   licence. Regenerate the JSON from those tables rather than copying the project's own
   `mapping.json`, and keep the attribution with the generated file.

Whichever source is used, verify the result against the device: a wrong `piid` does not error —
it silently reads or writes a different property, which is the worst failure mode.

## Safe bring-up

A pinned device can be told things it will act on. Bring up in this order:

1. **Listen only.** Start with the front and the broker, no mapping file, and watch the state
   channels. Nothing is sent to the device.
2. **Read.** Add the property map and answer `get_properties` from cached state. Replies are the
   values the device itself published.
3. **Write, one property at a time.** Start with a harmless, reversible one. Destructive
   actions stay `UNKNOWN` until the identifier is confirmed, and the adapter refuses them with
   `success=False` so they are forwarded instead of invented.

## Related

- `core/tls_frontend.py` — presents the certificate chain a pinned device accepts.
- `adapters/jsonmqtt/adapter.py` — the adapter documented here.
- `docs/protocol-servers.md` — the broker and the other listeners behind the front.
