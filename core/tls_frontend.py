"""TLS frontend — present a supplied TLS identity and hand the plaintext to a local backend.

Some devices only talk to a server whose certificate chains to a root baked into their
firmware; a front that presents a locally generated CA is refused no matter how valid the
name is. Nothing in the transport layer can work around that, and nothing should have to:
what such a device needs is a listener that presents *the* identity it trusts.

This module is that listener, kept generic on purpose. An entry is a port, a certificate pair
and a backend address. No vendor, hostname or protocol name belongs in the code:

    tls_frontend:
      enabled: true
      listeners:
        - name: device-mqtt
          listen_port: 19974
          backend_port: 1883          # the MQTT broker that is already running
          cert_file: /config/certs/chain.pem
          key_file: /config/certs/key.pem

One listener, one identity. Choosing a certificate by SNI on a shared context is not reliable
with Python's ``ssl`` on top of asyncio: ``load_cert_chain()`` inside ``sni_callback`` is
called, raises nothing, and the handshake still presents the context's original certificate
(verified on CPython 3.11 — see ``tests/test_tls_frontend.py``). Rather than ship a switch
that silently does nothing, a second name means a second listener on its own port. That also
matches the devices: their certificate often carries no subjectAltName, and the name they
send may mean nothing.

Because the decrypted stream is relayed byte for byte to a backend listener, every protocol
server that already exists keeps working untouched: MQTT devices reach the broker, CoAP over
TCP, Modbus and raw TCP reach their plugins, and the adapters keep parsing what they always
parsed. The front only changes *who signs the certificate*, not the protocol.

Limits, stated rather than discovered later: this terminates TLS over TCP. DTLS (CoAP over
UDP) and QUIC are out of scope, and the relay is a byte pump — it does not inspect or rewrite
the payload, which is the backend plugin's job.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import ssl
import stat
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# A device that starts a handshake and then goes quiet should not hold a socket for minutes.
HANDSHAKE_TIMEOUT = 15.0
# The relay is byte oriented; this only bounds memory per connection.
RELAY_CHUNK = 65536


@dataclass
class TLSFrontendListener:
    """A port that presents one TLS identity and relays the plaintext to one backend.

    ``hostnames`` is documentation, not routing: it records which names this identity is meant
    for, so a status dump tells an operator what the listener is for. It selects nothing.
    """

    name: str
    listen_port: int
    cert_file: str
    key_file: str
    listen_host: str = "0.0.0.0"
    backend_host: str = "127.0.0.1"
    backend_port: int = 1883
    hostnames: list[str] = field(default_factory=list)
    description: str = ""
    # The devices this front exists for present no client certificate. Demanding one is opt-in.
    require_client_cert: bool = False


class TLSFrontendError(Exception):
    """Raised when a listener cannot be built; the message names the listener and the file."""


def _check_key_permissions(path: Path) -> None:
    """Warn when a private key is readable by group/other.

    This key is what makes a pinned device connect, so a world-readable copy leaks the whole
    trust decision to every local user. Warn rather than fail: containers and NAS mounts
    routinely ignore modes, and refusing to start would be worse than a log line.
    """
    try:
        mode = path.stat().st_mode
    except OSError:
        return
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        logger.warning(
            "TLS frontend: key %s is accessible by group/other (mode %o); chmod 600 it",
            path,
            stat.S_IMODE(mode),
        )


def _require_file(listener_name: str, kind: str, value: str) -> None:
    if not value:
        raise TLSFrontendError(f"listener {listener_name}: {kind} is empty. Supply both files.")
    if not Path(value).is_file():
        raise TLSFrontendError(f"listener {listener_name}: {kind} does not exist: {value}")


def build_ssl_context(listener: TLSFrontendListener) -> Any:
    """Build the server context for one listener, failing loudly on a configuration mistake."""
    _require_file(listener.name, "cert_file", listener.cert_file)
    _require_file(listener.name, "key_file", listener.key_file)
    _check_key_permissions(Path(listener.key_file))

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    # Pinned devices are frequently old stacks: TLS 1.2 must stay available even when the peer
    # would prefer 1.3, and the chain they carry often violates Web PKI rules — we present it,
    # we do not ask a validator to bless it.
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    # These two options configure a *server* context: we are the endpoint the device dials, so
    # there is no server certificate for us to verify and no hostname for us to check.
    # verify_mode governs whether we demand a certificate *from the device*; the devices this
    # front exists for present none, so CERT_NONE is the default and CERT_OPTIONAL is opt-in.
    # Nothing here weakens verification of anything we connect to: outbound clients keep their
    # own policy.
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_OPTIONAL if listener.require_client_cert else ssl.CERT_NONE

    try:
        # load_cert_chain also proves the key belongs to the leaf: catching a mismatched pair at
        # start beats discovering it during a device's first handshake.
        ctx.load_cert_chain(certfile=listener.cert_file, keyfile=listener.key_file)
    except Exception as exc:
        raise TLSFrontendError(
            f"listener {listener.name}: cannot load {listener.cert_file} + "
            f"{listener.key_file}: {exc}"
        ) from exc

    return ctx


class TLSFrontend:
    """Owns the frontend listeners and their counters."""

    def __init__(self, listeners: list[TLSFrontendListener] | None = None) -> None:
        self.listeners = listeners or []
        self._servers: list[asyncio.AbstractServer] = []
        self._tasks: set[asyncio.Task] = set()
        self._stats: dict[str, dict[str, int]] = {
            listener.name: {
                "connections": 0,
                "bytes_to_backend": 0,
                "bytes_to_device": 0,
                "errors": 0,
            }
            for listener in self.listeners
        }

    # ── lifecycle ────────────────────────────────────────────────────────────────────────

    async def start(self) -> dict[str, str]:
        """Open every listener; one bad entry must not take the others down."""
        results: dict[str, str] = {}
        for listener in self.listeners:
            if not listener.listen_port:
                results[listener.name] = "skipped: no listen_port"
                continue
            try:
                ctx = build_ssl_context(listener)
            except TLSFrontendError as exc:
                logger.error("TLS frontend: %s", exc)  # noqa: TRY400 — expected config error, logged and skipped
                results[listener.name] = f"error: {exc}"
                continue
            try:
                server = await asyncio.start_server(
                    partial(self._handle, listener),
                    host=listener.listen_host,
                    port=listener.listen_port,
                    ssl=ctx,
                    ssl_handshake_timeout=HANDSHAKE_TIMEOUT,
                )
            except OSError as exc:
                logger.warning(
                    "TLS frontend: cannot listen on %s:%d — %s",
                    listener.listen_host,
                    listener.listen_port,
                    exc,
                )
                results[listener.name] = f"error: {exc}"
                continue
            self._servers.append(server)
            results[listener.name] = (
                f"listening on {listener.listen_host}:{listener.listen_port} "
                f"-> {listener.backend_host}:{listener.backend_port}"
            )
            logger.info(
                "TLS frontend %s: %s:%d -> %s:%d (identity %s)",
                listener.name,
                listener.listen_host,
                listener.listen_port,
                listener.backend_host,
                listener.backend_port,
                listener.cert_file,
            )
            if listener.hostnames:
                logger.info(
                    "TLS frontend %s: identity intended for %s (informational)",
                    listener.name,
                    ", ".join(listener.hostnames),
                )
        return results

    async def stop(self) -> None:
        for server in self._servers:
            server.close()
        for server in self._servers:
            with contextlib.suppress(Exception):
                await server.wait_closed()
        self._servers.clear()
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    @property
    def running(self) -> bool:
        return bool(self._servers)

    def status(self) -> list[dict[str, Any]]:
        """Report what is listening, with which identity, and how much passed through."""
        return [
            {
                "name": listener.name,
                "description": listener.description,
                "listen": f"{listener.listen_host}:{listener.listen_port}",
                "backend": f"{listener.backend_host}:{listener.backend_port}",
                "cert_file": listener.cert_file,
                "hostnames": list(listener.hostnames),
                "stats": dict(self._stats.get(listener.name, {})),
            }
            for listener in self.listeners
        ]

    # ── connection handling ──────────────────────────────────────────────────────────────

    async def _handle(self, listener: TLSFrontendListener, reader: Any, writer: Any) -> None:
        stats = self._stats.setdefault(
            listener.name,
            {"connections": 0, "bytes_to_backend": 0, "bytes_to_device": 0, "errors": 0},
        )
        stats["connections"] += 1
        peer = writer.get_extra_info("peername")
        sslobj = writer.get_extra_info("ssl_object")
        sni = getattr(sslobj, "server_hostname", None) if sslobj else None
        cipher = sslobj.cipher()[0] if sslobj and sslobj.cipher() else "?"
        version = getattr(sslobj, "version", lambda: "?")() if sslobj else "?"

        logger.debug(
            "TLS frontend %s: connection from %s (sni=%s, %s, %s)",
            listener.name,
            peer,
            sni or "-",
            version,
            cipher,
        )

        try:
            backend_reader, backend_writer = await asyncio.open_connection(
                listener.backend_host, listener.backend_port
            )
        except OSError as exc:
            stats["errors"] += 1
            logger.warning(
                "TLS frontend %s: backend %s:%d unreachable: %s",
                listener.name,
                listener.backend_host,
                listener.backend_port,
                exc,
            )
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            return

        def count_up(n: int) -> None:
            stats["bytes_to_backend"] += n

        def count_down(n: int) -> None:
            stats["bytes_to_device"] += n

        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        try:
            up, down = await asyncio.gather(
                self._pump(reader, backend_writer, count_up),
                self._pump(backend_reader, writer, count_down),
                return_exceptions=True,
            )
            if up or down:
                stats["errors"] += 1
                logger.debug("TLS frontend %s: relay ended with %r / %r", listener.name, up, down)
        finally:
            for closer in (writer, backend_writer):
                with contextlib.suppress(Exception):
                    closer.close()
            for waiter in (writer, backend_writer):
                with contextlib.suppress(Exception):
                    await waiter.wait_closed()
            if task is not None:
                self._tasks.discard(task)

    @staticmethod
    async def _pump(src: Any, dst: Any, counter: Any) -> None:
        """Copy one direction until EOF, counting bytes for the status report."""
        try:
            while True:
                chunk = await src.read(RELAY_CHUNK)
                if not chunk:
                    break
                counter(len(chunk))
                dst.write(chunk)
                await dst.drain()
        finally:
            with contextlib.suppress(Exception):
                if dst.can_write_eof():
                    dst.write_eof()


def build_listeners(config: Any) -> list[TLSFrontendListener]:
    """Turn the ``tls_frontend`` config section into listeners.

    Separate from ``start`` so tests — and a dry run — can validate a configuration without
    opening a socket or reading a key.
    """
    entries = getattr(config, "listeners", None) or []
    listeners: list[TLSFrontendListener] = []
    for index, entry in enumerate(entries):
        if not getattr(entry, "enabled", True):
            continue
        listeners.append(
            TLSFrontendListener(
                name=getattr(entry, "name", "") or f"frontend-{index}",
                listen_host=getattr(entry, "listen_host", "0.0.0.0") or "0.0.0.0",
                listen_port=int(getattr(entry, "listen_port", 0) or 0),
                backend_host=getattr(entry, "backend_host", "127.0.0.1") or "127.0.0.1",
                backend_port=int(getattr(entry, "backend_port", 1883) or 1883),
                cert_file=getattr(entry, "cert_file", "") or "",
                key_file=getattr(entry, "key_file", "") or "",
                hostnames=list(getattr(entry, "hostnames", []) or []),
                description=getattr(entry, "description", "") or "",
                require_client_cert=bool(getattr(entry, "require_client_cert", False)),
            )
        )
    return listeners


async def start_tls_frontend(config: Any) -> TLSFrontend | None:
    """Start the frontend from a config section; returns None when disabled or empty."""
    if config is None or not bool(getattr(config, "enabled", False)):
        logger.info("TLS frontend is disabled (tls_frontend.enabled)")
        return None
    listeners = build_listeners(config)
    if not listeners:
        logger.warning("TLS frontend is enabled but no listener is active")
        return None
    frontend = TLSFrontend(listeners)
    results = await frontend.start()
    for name, status in results.items():
        if status.startswith("error"):
            logger.error("TLS frontend %s: %s", name, status)
        else:
            logger.info("TLS frontend %s: %s", name, status)
    return frontend
