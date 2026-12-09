"""TLS frontend: present a supplied identity and relay the plaintext to a backend.

These tests use their own throwaway CA and leaves, so they prove the mechanism without any
vendor material and without a device:

* what is presented is the identity the operator configured — the whole point, since a device
  that pins its cloud only accepts the chain it was built with;
* the decrypted bytes reach the backend and come back, so every existing protocol plugin keeps
  working behind the front;
* a client that trusts a different CA is refused, which is what makes the front meaningful
  rather than decorative;
* two identities are two listeners, and each presents its own chain;
* configuration mistakes fail at start with a message that names the listener and the file.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import ipaddress
import socket
import ssl
from pathlib import (
    Path,  # noqa: TC003 — with `from __future__ import annotations`, Path only appears in annotations
)

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from core.tls_frontend import (
    TLSFrontend,
    TLSFrontendError,
    TLSFrontendListener,
    build_listeners,
    build_ssl_context,
)

# ── fixtures: a throwaway PKI ────────────────────────────────────────────────────────────


def _make_ca(directory: Path, name: str = "test-ca") -> tuple[Path, object]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path = directory / f"{name}.pem"
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return path, key


def _make_leaf(
    directory: Path,
    ca_key: object,
    ca_path: Path,
    common_name: str,
    hostnames: list[str] | None = None,
) -> tuple[Path, Path]:
    ca_cert = x509.load_pem_x509_certificate(ca_path.read_bytes())
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = dt.datetime.now(dt.UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)]))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
    )
    if hostnames:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName(h) for h in hostnames]), critical=False
        )
    cert = builder.sign(ca_key, hashes.SHA256())
    cert_path = directory / f"{common_name}.pem"
    key_path = directory / f"{common_name}.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


@pytest.fixture
def pki(tmp_path: Path) -> dict:
    """A CA, two leaves for two names, plus an unrelated CA."""
    ca_path, ca_key = _make_ca(tmp_path, "test-ca")
    cert_a, key_a = _make_leaf(tmp_path, ca_key, ca_path, "device-a", ["a.example.test"])
    cert_b, key_b = _make_leaf(tmp_path, ca_key, ca_path, "device-b", ["b.example.test"])
    other_ca_path, _ = _make_ca(tmp_path, "other-ca")
    return {
        "ca": ca_path,
        "cert": cert_a,
        "key": key_a,
        "cert_b": cert_b,
        "key_b": key_b,
        "other_ca": other_ca_path,
    }


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _echo_backend() -> tuple[asyncio.AbstractServer, int]:
    """A TCP echo server: stands in for the MQTT broker or any other protocol plugin."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                writer.write(b"echo:" + chunk)
                await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, int(server.sockets[0].getsockname()[1])


def _client_context(ca: Path) -> ssl.SSLContext:
    return ssl.create_default_context(cafile=str(ca))


def _presented_cn(writer: asyncio.StreamWriter) -> str:
    cert = writer.get_extra_info("ssl_object").getpeercert()
    return dict(x[0] for x in cert["subject"])["commonName"]


MOCK_PORT = 19974
MOCK_BACKEND_PORT = 1883


def _listener(
    name: str, port: int, backend_port: int, cert: Path, key: Path, **kwargs: object
) -> TLSFrontendListener:
    return TLSFrontendListener(
        name=name,
        listen_port=port,
        backend_port=backend_port,
        cert_file=str(cert),
        key_file=str(key),
        **kwargs,  # type: ignore[arg-type]
    )


# ── the mechanism ────────────────────────────────────────────────────────────────────────


def test_presents_the_supplied_identity_and_relays_both_ways(pki: dict) -> None:
    """What the device sees is the configured chain; what it sends reaches the backend."""

    async def scenario() -> None:
        backend, backend_port = await _echo_backend()
        frontend = TLSFrontend(
            [_listener("pinned", _free_port(), backend_port, pki["cert"], pki["key"])]
        )
        await frontend.start()
        try:
            reader, writer = await asyncio.open_connection(
                "127.0.0.1",
                frontend.listeners[0].listen_port,
                ssl=_client_context(pki["ca"]),
                server_hostname="a.example.test",
            )
            assert _presented_cn(writer) == "device-a"

            writer.write(b"ping")
            await writer.drain()
            assert await asyncio.wait_for(reader.read(64), timeout=5) == b"echo:ping"

            writer.close()
            await writer.wait_closed()

            stats = frontend.status()[0]["stats"]
            assert stats["connections"] == 1
            assert stats["bytes_to_backend"] == len(b"ping")
            assert stats["bytes_to_device"] == len(b"echo:ping")
        finally:
            await frontend.stop()
            backend.close()

    asyncio.run(scenario())


def test_a_client_trusting_another_ca_is_refused(pki: dict) -> None:
    """The front is not a plaintext hole: an unrelated trust store cannot complete a handshake."""

    async def scenario() -> None:
        backend, backend_port = await _echo_backend()
        frontend = TLSFrontend(
            [_listener("pinned", _free_port(), backend_port, pki["cert"], pki["key"])]
        )
        await frontend.start()
        try:
            with pytest.raises(ssl.SSLError):
                await asyncio.open_connection(
                    "127.0.0.1",
                    frontend.listeners[0].listen_port,
                    ssl=_client_context(pki["other_ca"]),
                    server_hostname="a.example.test",
                )
        finally:
            await frontend.stop()
            backend.close()

    asyncio.run(scenario())


def test_two_names_are_two_listeners_with_their_own_chains(pki: dict) -> None:
    """A second identity is a second port: each listener presents exactly its own chain."""

    async def scenario() -> None:
        backend, backend_port = await _echo_backend()
        frontend = TLSFrontend(
            [
                _listener("first", _free_port(), backend_port, pki["cert"], pki["key"]),
                _listener("second", _free_port(), backend_port, pki["cert_b"], pki["key_b"]),
            ]
        )
        await frontend.start()
        try:
            ctx = _client_context(pki["ca"])
            for listener, hostname, expected in (
                (frontend.listeners[0], "a.example.test", "device-a"),
                (frontend.listeners[1], "b.example.test", "device-b"),
            ):
                reader, writer = await asyncio.open_connection(
                    "127.0.0.1", listener.listen_port, ssl=ctx, server_hostname=hostname
                )
                assert _presented_cn(writer) == expected
                writer.close()
                await writer.wait_closed()
        finally:
            await frontend.stop()
            backend.close()

    asyncio.run(scenario())


def test_a_device_sending_no_sni_is_still_served(pki: dict) -> None:
    """Pinned devices often send no usable SNI; the listener must not depend on it."""

    async def scenario() -> None:
        backend, backend_port = await _echo_backend()
        frontend = TLSFrontend(
            [_listener("pinned", _free_port(), backend_port, pki["cert"], pki["key"])]
        )
        await frontend.start()
        try:
            ctx = _client_context(pki["ca"])
            ctx.check_hostname = False  # deliberate: this client sends no SNI at all
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", frontend.listeners[0].listen_port, ssl=ctx
            )
            writer.write(b"hi")
            await writer.drain()
            assert await asyncio.wait_for(reader.read(64), timeout=5) == b"echo:hi"
            writer.close()
            await writer.wait_closed()
        finally:
            await frontend.stop()
            backend.close()

    asyncio.run(scenario())


def test_dead_backend_is_counted_and_the_listener_survives(pki: dict) -> None:
    """A backend that is down must not take the front down with it."""

    async def scenario() -> None:
        frontend = TLSFrontend(
            [_listener("pinned", _free_port(), _free_port(), pki["cert"], pki["key"])]
        )
        await frontend.start()
        try:
            assert frontend.running is True
            reader, writer = await asyncio.open_connection(
                "127.0.0.1",
                frontend.listeners[0].listen_port,
                ssl=_client_context(pki["ca"]),
                server_hostname="a.example.test",
            )
            await asyncio.sleep(0.2)
            assert await reader.read(1) == b""  # the front closed the connection
            writer.close()
            await writer.wait_closed()
            stats = frontend.status()[0]["stats"]
            assert stats["connections"] == 1
            assert stats["errors"] == 1
            assert frontend.running is True
        finally:
            await frontend.stop()

    asyncio.run(scenario())


def test_one_bad_entry_does_not_stop_the_others(pki: dict, tmp_path: Path) -> None:
    """A misconfigured listener is reported, and the healthy one keeps working."""

    async def scenario() -> None:
        backend, backend_port = await _echo_backend()
        frontend = TLSFrontend(
            [
                TLSFrontendListener(
                    name="broken",
                    listen_port=_free_port(),
                    backend_port=backend_port,
                    cert_file=str(tmp_path / "nope.pem"),
                    key_file=str(pki["key"]),
                ),
                _listener("healthy", _free_port(), backend_port, pki["cert"], pki["key"]),
            ]
        )
        results = await frontend.start()
        try:
            assert results["broken"].startswith("error:")
            assert "nope.pem" in results["broken"]
            assert results["healthy"].startswith("listening on")
            reader, writer = await asyncio.open_connection(
                "127.0.0.1",
                frontend.listeners[1].listen_port,
                ssl=_client_context(pki["ca"]),
                server_hostname="a.example.test",
            )
            writer.write(b"x")
            await writer.drain()
            assert await asyncio.wait_for(reader.read(16), timeout=5) == b"echo:x"
            writer.close()
            await writer.wait_closed()
        finally:
            await frontend.stop()
            backend.close()

    asyncio.run(scenario())


def test_status_reports_identity_and_expected_names(pki: dict) -> None:
    async def scenario() -> None:
        backend, backend_port = await _echo_backend()
        frontend = TLSFrontend(
            [
                _listener(
                    "pinned",
                    _free_port(),
                    backend_port,
                    pki["cert"],
                    pki["key"],
                    hostnames=["*.mt.eu.example.test"],
                    description="device MQTT",
                )
            ]
        )
        await frontend.start()
        try:
            entry = frontend.status()[0]
            assert entry["name"] == "pinned"
            assert entry["cert_file"].endswith("device-a.pem")
            assert entry["hostnames"] == ["*.mt.eu.example.test"]
            assert entry["backend"] == f"127.0.0.1:{backend_port}"
            assert entry["stats"]["connections"] == 0
        finally:
            await frontend.stop()
            backend.close()

    asyncio.run(scenario())


# ── configuration handling ──────────────────────────────────────────────────────────────


def test_context_error_names_the_listener_and_the_missing_file(pki: dict, tmp_path: Path) -> None:
    listener = TLSFrontendListener(
        name="broken",
        listen_port=1234,
        cert_file=str(tmp_path / "nope.pem"),
        key_file=str(pki["key"]),
    )
    with pytest.raises(TLSFrontendError) as excinfo:
        build_ssl_context(listener)
    message = str(excinfo.value)
    assert "nope.pem" in message
    assert "broken" in message


def test_context_rejects_a_key_that_does_not_match_the_cert(pki: dict) -> None:
    """A mismatched pair is the classic mistake; it must fail at start, not at handshake."""
    listener = TLSFrontendListener(
        name="mismatch",
        listen_port=1234,
        cert_file=str(pki["cert"]),
        key_file=str(pki["key_b"]),
    )
    with pytest.raises(TLSFrontendError):
        build_ssl_context(listener)


def test_listener_without_certificate_is_an_error_not_a_crash() -> None:
    listener = TLSFrontendListener(name="empty", listen_port=1234, cert_file="", key_file="")
    with pytest.raises(TLSFrontendError) as excinfo:
        build_ssl_context(listener)
    assert "empty" in str(excinfo.value)


def test_build_listeners_from_config_skips_disabled_entries() -> None:
    class Entry:
        def __init__(self, name: str, enabled: bool) -> None:
            self.name = name
            self.enabled = enabled
            self.description = ""
            self.listen_host = "0.0.0.0"
            self.listen_port = 19974
            self.backend_host = "127.0.0.1"
            self.backend_port = 1883
            self.cert_file = "/certs/chain.pem"
            self.key_file = "/certs/key.pem"
            self.hostnames = ["*.iot.example.com"]
            self.require_client_cert = False

    class Section:
        enabled = True
        listeners = [Entry("on", True), Entry("off", False)]

    listeners = build_listeners(Section())
    assert [entry.name for entry in listeners] == ["on"]
    only = listeners[0]
    assert only.listen_port == MOCK_PORT
    assert only.backend_port == MOCK_BACKEND_PORT
    assert only.cert_file == "/certs/chain.pem"
    assert only.hostnames == ["*.iot.example.com"]


def test_build_listeners_uses_the_config_defaults() -> None:
    class Entry:
        name = "minimal"
        enabled = True

    class Section:
        enabled = True
        listeners = [Entry()]

    only = build_listeners(Section())[0]
    assert only.backend_host == "127.0.0.1"
    assert only.backend_port == MOCK_BACKEND_PORT
    assert only.listen_host == "0.0.0.0"
    assert only.cert_file == ""


def test_loopback_backend_address_is_accepted(pki: dict) -> None:
    """Guard the backend host against being treated as anything but a plain address."""

    async def scenario() -> None:
        backend, backend_port = await _echo_backend()
        frontend = TLSFrontend(
            [
                _listener(
                    "local",
                    _free_port(),
                    backend_port,
                    pki["cert"],
                    pki["key"],
                    listen_host="127.0.0.1",
                    backend_host=str(ipaddress.ip_address("127.0.0.1")),
                )
            ]
        )
        results = await frontend.start()
        try:
            assert results["local"].startswith("listening on 127.0.0.1:")
        finally:
            await frontend.stop()
            backend.close()

    asyncio.run(scenario())
