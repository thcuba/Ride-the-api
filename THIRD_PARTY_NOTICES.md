# Third-party notices

Ride-the-API is MIT-licensed (see `LICENSE`). Some of its vendor-neutral machinery was
adapted from other MIT-licensed projects. This file records what came from where, so the
debt is visible rather than buried in a commit message.

Nothing here is a runtime dependency. These are ideas and patterns that were read, reduced
to their vendor-neutral part, and re-implemented against Ride-the-API's own vocabulary.

## JustAnotherPU/mova-local-ha

<https://github.com/JustAnotherPU/mova-local-ha>

Reviewed at commit `b7eebcffeb47e54c5a5d5e1a74151b6889e1aa4e` (2026-12-10). The claims below
were checked against that tree, not against a README.

```
MIT License

Copyright (c) JustAnotherPU

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

### What was borrowed

| File | Upstream origin | What it is |
| --- | --- | --- |
| `core/safety.py` | `mova_local/guard.py` (rules R1–R4) | The "validate and return a canonical copy" contract: a caller must publish only the copy the gate produced, so unvalidated keys cannot reach a device. Reduced to the mechanism — the rules themselves are declared per device. |
| `core/dedup.py` | `mova_local/guard.py` (duplicate-request cache) | The short-window request-id cache that makes a retry a repeat answer instead of a second command. |
| `core/mqtt_discovery.py` | `mova_local/discovery.py` | The Home Assistant MQTT discovery topic layout (`{prefix}/{platform}/{node_id}/{object_id}/config`) and the retained-publish convention. The transport is `paho-mqtt`, not a hand-rolled codec, and the payloads are built from Ride-the-API's own entity descriptors. |
| `core/entity_model.py` | `mova_local/entities.py` | The idea that a device's capabilities, not its brand, decide which Home Assistant platforms it gets. The capability vocabulary and the descriptor shape are Ride-the-API's own. |
| `core/connectors/mova.py` | `mova_local/commands.py`, `mova_local/tables.py`, `docs/PROTOCOL.md` | The robot's own vocabulary: the `/ctrl/<DID>/` and `/status/<DID>/...` topic shapes, the request/reply envelope, and the `siid`/`piid`/`aiid` tables. These are facts about the hardware, and there is no way to speak to the robot without them, so they are reproduced as data (`PROPERTIES`, `ACTIONS`) rather than re-derived. Everything above them — the canonical translation, the command outcomes, the cycle history — is Ride-the-API's. |
| `core/preflight.py` | `mova_local/preflight.py` | The shape of a diagnostic: one `Result` per check with an `id`, an outcome, a message and a detail bag, and the rule that a report never contains a credential. The checks themselves are Ride-the-API's. |
| `core/cycle_history.py` | `hisense_local/cycles.py` | The cycle record (start, program, outcome, energy) and the store that keeps the last N of them, degrades to memory when the file is unreadable, and never wipes a file it could not parse. |
| `core/safety.py` (quiet hours) | `hisense_local/gate.py`, `mova_local/guard.py` | The `HH:MM-HH:MM` window and the inhibit flag, both judged at the moment the command would run rather than when it was requested, and the rule that stop/pause/dock are never held. |

### What was deliberately not borrowed

- The MOVA/Dreame HTTP API contract and its TLS requirements. Ride-the-API's Home Assistant
  path is MQTT discovery plus a REST control plane, not a vendor-cloud emulator.
- Brand names, entity ids, and discovery payloads. A new vendor is a new adapter here, not a
  new branch in someone else's guard.
- The vendor's private root CA. The robot pins it, so the chain is the deployment's to supply
  (`ca_file`); this repository ships none.

## JustAnotherPU/hisense-local-ha

<https://github.com/JustAnotherPU/hisense-local-ha>

Reviewed at the same time as `mova-local-ha`, under the same MIT licence and the same
copyright holder. What was read: `hisense_local/gate.py` and `hisense_local/cycles.py`.

| File | Upstream origin | What it is |
| --- | --- | --- |
| `core/safety.py` | `hisense_local/gate.py` | Quiet hours as a window on the command, not on the device: a command inside the window is held, and the window is re-evaluated when the held command would actually run. |
| `core/cycle_history.py` | `hisense_local/cycles.py` | The bounded cycle log with a degraded mode: an unreadable file becomes memory-only instead of an error, and is never overwritten while degraded. |
| `core/device_catalog.py` (`record_cycle`) | `hisense_local/cycles.py` | Recording a finished cycle and emitting the event that says so in one call, so a connector cannot do one without the other. |

No code from this project is present verbatim; the mechanisms were re-implemented against
Ride-the-API's own types.

## Tasshack/dreame-vacuum

<https://github.com/Tasshack/dreame-vacuum>

Reviewed at commit `fec086caf064f2681e8bcc7be20a0d0ef54f444d`.

```
MIT License

Copyright (c) 2022 Tasshack

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

No code from this project is present. It is credited because `JustAnotherPU/mova-local-ha`
carries its tables, and because it is the reference implementation for the robot-vacuum
vocabulary that Ride-the-API's `cleaning_control` / `battery_monitoring` capabilities are
modelled on.

## Layout references (no code taken)

These were read for how a Home Assistant custom component is structured, not copied:

- <https://github.com/thcuba/homeassistant-koolnova> — the config-flow / coordinator /
  entity split this repository's `custom_components/ride_the_api/` follows.
- <https://github.com/JustAnotherPU/ha-vogels-motionmount-ble> — `hacs.json` shape and
  repository layout for a HACS-installable integration.

## Keeping this file honest

If you adapt code from another project, add it here with its licence text and say which file
it landed in. A credit that names the wrong file is worse than no credit, because it sends
the next reader looking in the wrong place.

Each entry above names the commit that was actually read. When you re-check a credit, update
that commit rather than adding a second entry, so the file keeps describing the present
instead of accumulating history.

Last reviewed: 2026-12-10.
