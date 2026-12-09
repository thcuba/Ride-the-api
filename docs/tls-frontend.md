# TLS frontend

Some devices refuse to talk to anything but their own cloud: the certificate chain is baked
into their firmware, and a locally generated CA is rejected no matter how valid the name on it
is. There is no transport trick around that — the only workable answer is to present the chain
the device was built to trust.

The TLS frontend does exactly that and nothing more. It terminates TLS on a port, presents a
certificate pair you supply, and relays the decrypted bytes to a listener that already exists.

```yaml
# config/config.yaml
tls_frontend:
  enabled: true
  listeners:
    - name: appliance-mqtt
      description: "appliance that pins its cloud certificate"
      listen_host: "0.0.0.0"
      listen_port: 19974          # the port the device dials
      backend_host: "127.0.0.1"
      backend_port: 1883          # the MQTT broker that is already running
      cert_file: /config/certs/chain.pem
      key_file: /config/certs/key.pem
      hostnames: ["*.iot.example.com"]   # documentation only, shown in the status report
```

## Why the backend is the existing listener

The front is a byte pump. It decrypts and forwards; it does not parse, rewrite or answer. That
means every protocol server already in the project keeps working unchanged behind it: MQTT
reaches the broker, CoAP over TCP, Modbus and raw TCP reach their plugins, and the adapters keep
parsing what they always parsed. The front changes *who signs the certificate*, not the protocol.

It also means the ordering matters: the front is started **after** the protocol servers, so the
backend is already listening when the first device connects.

## One listener, one identity

Certificate selection by SNI on a shared context is not reliable with Python's `ssl` on top of
asyncio: `load_cert_chain()` inside `sni_callback` is called, raises nothing, and the handshake
still presents the context's original certificate (verified on CPython 3.11; see
`tests/test_tls_frontend.py`). Shipping a switch that silently does nothing would be worse than
not having it, so a second name is a second listener on its own port. Devices agree with this
design anyway: their certificate often carries no `subjectAltName`, and the name they send may
mean nothing at all.

## Key material

The certificate pair is whatever the device accepts; the project never ships one. Keep both files
outside the repository and restrict them:

```bash
install -m 600 chain.pem key.pem /config/certs/
```

The front warns at start when a key is readable by group or other, and fails with a message that
names the listener and the file when a pair is missing or the key does not match the certificate.
`load_cert_chain()` is what proves the match, so a swapped pair is caught before a device's first
handshake instead of during it.

## What it does not do

- **No DTLS and no QUIC.** This terminates TLS over TCP. CoAP over UDP and HTTP/3 are out of
  scope.
- **No client certificates by default.** The devices this exists for present none; set
  `require_client_cert: true` to demand one.
- **No payload awareness.** The relay does not inspect or rewrite what passes through — that is
  the backend plugin's job.

## Bring-up

1. Point the device's hostname at this host (the DNS layer already does it for hostnames an
   adapter declares, or add the name to `dns.intercept`).
2. Start with the front only and watch its log: a connection line carries the SNI, the TLS
   version and the cipher, and shows whether the handshake completed at all.
3. `status()` on the frontend reports, per listener, the identity in use and counters for
   connections and bytes in both directions — enough to tell "the device connected and said
   nothing" from "the device never connected".

If the handshake fails with the device retrying, the identity is not the one it accepts: that is
the first thing to check, not the mapping.
