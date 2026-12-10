# Third-party notices

Ride-the-API is MIT-licensed (see `LICENSE`). Some of its vendor-neutral machinery was
adapted from other MIT-licensed projects. This file records what came from where, so the
debt is visible rather than buried in a commit message.

Nothing here is a runtime dependency. These are ideas and patterns that were read, reduced
to their vendor-neutral part, and re-implemented against Ride-the-API's own vocabulary.

## JustAnotherPU/mova-local-ha

<https://github.com/JustAnotherPU/mova-local-ha>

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

### What was deliberately not borrowed

- The vendor protocol, topic layout, and `siid`/`aiid` tables. Those are facts about one
  vendor's hardware; Ride-the-API takes them from configuration or from an adapter, never
  from a borrowed constant.
- The MOVA/Dreame HTTP API contract and its TLS requirements. Ride-the-API's Home Assistant
  path is MQTT discovery plus a REST control plane, not a vendor-cloud emulator.
- Brand names, entity ids, and discovery payloads. A new vendor is a new adapter here, not a
  new branch in someone else's guard.

## Tasshack/dreame-vacuum

<https://github.com/Tasshack/dreame-vacuum>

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
