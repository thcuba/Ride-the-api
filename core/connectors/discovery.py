"""Find the devices before configuring them.

The first obstacle for anyone who is not the author is not the protocol: it is not knowing what is
on the network. This module answers that, and it deliberately never touches credentials — a
discovery result says *what* was found, not *how to log in to it*. Keys stay where they belong:
in the environment, under ``${ENV_VAR}`` references.

Two probes, both cheap and both optional:

* **broadcast** — Midea appliances answer a UDP datagram on 6445 with their identity. No IP range
  needed, works because it is how the vendor app finds them too.
* **ports** — a TCP connect scan of the ports this project knows, when someone hands it a subnet.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import ipaddress
import logging
import socket
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

logger = logging.getLogger(__name__)

# Ports this project already understands, with what speaks there. Nothing here is a secret and
# nothing here is a credential: it is a map of the neighbourhood.
KNOWN_PORTS: dict[int, str] = {
    6445: "midea",
    56800: "haier",
    19974: "mova",
    19973: "dreame",
}

MAX_HOSTS = 1024
SCAN_WORKERS = 128
DEFAULT_TIMEOUT = 0.4


@dataclass
class FoundDevice:
    """Something that answered. Enough to configure it, and no more."""

    protocol: str
    host: str
    port: int
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol": self.protocol,
            "host": self.host,
            "port": self.port,
            "details": dict(self.details),
        }


def discover_midea() -> list[FoundDevice]:
    """Ask the Midea devices on the wire who they are.

    Uses the library's own discovery, which is what Home Assistant uses. No token is involved: a
    device announces itself before anyone authenticates.
    """
    try:
        from midealocal.discover import discover as midea_discover  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001 - l'extra [midea] può non essere installato
        logger.info("Discovery: midea-local non installato (%s)", exc)
        return []
    try:
        found = midea_discover()
        # In midea-local la discovery e' una coroutine: trattarla come un dict ha gia' prodotto un
        # 500 sulla rotta. Si accettano entrambe le forme, cosi' un cambio di libreria non rompe.
        if inspect.isawaitable(found):
            found = _run_awaitable(found)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Discovery: broadcast Midea fallito: %s", exc)
        return []
    devices: list[FoundDevice] = []
    for device_id, info in (found or {}).items():
        devices.append(
            FoundDevice(
                protocol="midea",
                host=str(info.get("ip_address", "")),
                port=int(info.get("port", 6445)),
                details={
                    "device_id": device_id,
                    "type": info.get("type"),
                    "model": info.get("model", ""),
                    "sn": info.get("sn", ""),
                    "protocol": info.get("protocol"),
                    # Un token/key non compaiono qui di proposito: la scoperta non è un login.
                    "needs": "token e key dal cloud Midea, una volta sola",
                },
            )
        )
    return devices


async def _awaited(value: Any) -> Any:
    return await value


def _run_awaitable(value: Any) -> Any:
    """Run a coroutine to completion, also when somebody else's loop is already running."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_awaited(value))
    # Un loop attivo nel thread corrente: bloccare qui sarebbe un deadlock, quindi si delega.
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _awaited(value)).result(timeout=60)


def _probe(host: str, port: int, timeout: float) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        return sock.connect_ex((host, port)) == 0
    except OSError:
        return False
    finally:
        sock.close()


def probe_ports(
    hosts: Iterable[str],
    ports: dict[int, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    workers: int = SCAN_WORKERS,
) -> list[FoundDevice]:
    """Which of these hosts answer on a port we understand.

    In parallelo: una /24 in sequenza sono oltre tre minuti, e un endpoint che ci mette tre minuti
    non lo usa nessuno. Con 128 thread sono pochi secondi, e il carico su ogni host resta un singolo
    tentativo di connessione.
    """
    known = ports or KNOWN_PORTS
    targets = [(host, port, protocol) for host in hosts for port, protocol in known.items()]
    if not targets:
        return []
    found: list[FoundDevice] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = pool.map(lambda item: (item, _probe(item[0], item[1], timeout)), targets)
        for (host, port, protocol), answered in results:
            if answered:
                found.append(FoundDevice(protocol=protocol, host=host, port=port))
    return found


def hosts_in(subnet: str) -> list[str]:
    """Hosts of a subnet, bounded: a /16 would take longer than anyone's patience."""
    network = ipaddress.ip_network(subnet, strict=False)
    hosts = [str(host) for host in network.hosts()]
    if len(hosts) > MAX_HOSTS:
        logger.warning(
            "Discovery: %s has %d hosts, only the first %d are scanned",
            subnet,
            len(hosts),
            MAX_HOSTS,
        )
        hosts = hosts[:MAX_HOSTS]
    return hosts


def discover(
    subnet: str | None = None,
    ports: dict[int, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Everything we can find without credentials. A subnet is optional; broadcast is not."""
    devices = discover_midea()
    scanned: list[str] = []
    if subnet:
        try:
            scanned = hosts_in(subnet)
        except ValueError as exc:
            return {
                "error": f"invalid subnet {subnet!r}: {exc}",
                "devices": [d.to_dict() for d in devices],
            }
        devices.extend(probe_ports(scanned, ports, timeout))
    # dedupe per (protocol, host, port): broadcast e scan possono trovare lo stesso dispositivo
    unique: dict[tuple[str, str, int], FoundDevice] = {}
    for device in devices:
        unique.setdefault((device.protocol, device.host, device.port), device)
    return {
        "devices": [device.to_dict() for device in unique.values()],
        "count": len(unique),
        "scanned_hosts": len(scanned),
    }
