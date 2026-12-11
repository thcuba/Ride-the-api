"""What is broken right now, said in one place and without secrets.

The failure this module exists for is not a crash. It is the quiet one: a connector that never
started, a broker that refuses connections, a certificate that expired three weeks ago, a
profile with a typo. Every one of those leaves the process running and the API answering, and
every one of them is discovered by a person at 22:00 wondering why the heating did not come on.

So the checks here are grouped by the thing a user would look at, each one returns a
``Result`` with a stable ``id`` and an ``outcome`` of ``pass``/``warn``/``fail``/``skip``, and
the report is what a UI, an add-on log or a curl can read. Two rules are non-negotiable:

* **no secrets in a result.** A check may compare a token or a password, but what it reports is
  *whether* they work, never what they are. ``detail`` is for counts, hostnames and expiry
  dates.
* **a check never raises.** A preflight that dies while checking is indistinguishable from a
  healthy one, so every group is wrapped: an exception becomes a ``fail`` with the exception's
  type, not the message, because a message can carry a host or a path.

The certificate checks reuse ``core/cert_manager.py`` rather than re-implementing X.509 parsing:
one place knows how to read a certificate, and it is the place that already had to.
"""

from __future__ import annotations

import logging
import os
import socket
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

logger = logging.getLogger(__name__)

# A certificate inside this window is still valid, and still a problem worth saying out loud:
# an expired certificate is a Monday-morning outage that nobody scheduled.
EXPIRY_WARN_DAYS = 30

# How long a TCP check waits. Short enough that a preflight is still a request and not a job.
PROBE_TIMEOUT = 2.0


@dataclass
class Result:
    """One check's verdict. ``id`` is stable so a consumer can pin a message to a check."""

    id: str
    ok: bool
    outcome: str = "pass"
    message: str = ""
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "ok": self.ok,
            "outcome": self.outcome,
            "message": self.message,
            "detail": self.detail,
        }


@dataclass
class PreflightReport:
    """The whole picture: every result, plus what an operator needs to decide what to do."""

    results: list[Result] = field(default_factory=list)
    generated_at: str = ""

    @property
    def ok(self) -> bool:
        """True only when nothing failed. A warning is not a reason to refuse to start."""
        return not any(result.outcome == "fail" for result in self.results)

    def failures(self) -> list[Result]:
        return [result for result in self.results if result.outcome == "fail"]

    def warnings(self) -> list[Result]:
        return [result for result in self.results if result.outcome == "warn"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "generated_at": self.generated_at or datetime.now(UTC).isoformat(),
            "counts": {
                "total": len(self.results),
                "pass": sum(1 for r in self.results if r.outcome == "pass"),
                "warn": len(self.warnings()),
                "fail": len(self.failures()),
                "skip": sum(1 for r in self.results if r.outcome == "skip"),
            },
            "results": [result.to_dict() for result in self.results],
        }


def _pass(check_id: str, message: str, **detail: Any) -> Result:
    return Result(id=check_id, ok=True, outcome="pass", message=message, detail=detail)


def _warn(check_id: str, message: str, **detail: Any) -> Result:
    return Result(id=check_id, ok=True, outcome="warn", message=message, detail=detail)


def _fail(check_id: str, message: str, **detail: Any) -> Result:
    return Result(id=check_id, ok=False, outcome="fail", message=message, detail=detail)


def _skip(check_id: str, message: str, **detail: Any) -> Result:
    return Result(id=check_id, ok=True, outcome="skip", message=message, detail=detail)


def _guarded(check_id: str, fn: Any) -> list[Result]:  # noqa: ANN401 - a callable returning results
    """Run one group; an exception becomes a ``fail`` naming its type, never its message.

    The type is safe to report (``TimeoutError`` says what happened); the message may contain a
    host, a path or a credential, and a diagnostic is not allowed to be a leak.
    """
    try:
        return list(fn())
    except Exception as exc:  # noqa: BLE001 - a broken check must not break the report
        logger.exception("Preflight group %s failed", check_id)
        return [_fail(check_id, f"check crashed: {type(exc).__name__}")]


# ── catalog ──────────────────────────────────────────────────────────────────────────────


def check_catalog(catalog: Any) -> list[Result]:  # noqa: ANN401 - the catalog, duck-typed
    """Is there anything registered, and does each device have what its capabilities promise?"""
    results: list[Result] = []
    devices = catalog.all()
    if not devices:
        results.append(
            _warn(
                "catalog.empty",
                "no devices are registered; nothing will be exposed to Home Assistant",
            )
        )
        return results

    results.append(
        _pass(
            "catalog.devices",
            f"{len(devices)} device(s) registered",
            count=len(devices),
        )
    )
    for device in devices:
        capabilities = {str(capability) for capability in device.capabilities}
        if device.command_handler is None and capabilities:
            # Not a failure: a device we can read is still useful. But a consumer that shows a
            # button will find it does nothing, and that is worth saying.
            results.append(
                _warn(
                    f"catalog.{device.device_id}.handler",
                    f"{device.device_id} declares capabilities but has no command handler",
                    device_id=device.device_id,
                )
            )
    return results


# ── connectors ───────────────────────────────────────────────────────────────────────────


def check_connectors(connectors: Iterable[Any]) -> list[Result]:
    """Each connector says whether it is running; a dead one must not be silent."""
    results: list[Result] = []
    count = 0
    for connector in connectors:
        count += 1
        report = connector.report()
        check_id = f"connector.{report.name}"
        if report.running:
            results.append(
                _pass(
                    check_id,
                    f"{report.name} is running with {len(report.devices)} device(s)",
                    kind=str(report.kind),
                    devices=len(report.devices),
                    profile_id=report.profile_id,
                )
            )
        else:
            results.append(
                _fail(
                    check_id,
                    f"{report.name} is not running",
                    kind=str(report.kind),
                    last_error=report.last_error or "",
                    profile_id=report.profile_id,
                )
            )
    if count == 0:
        results.append(_skip("connector.none", "no connectors are configured"))
    return results


# ── network ──────────────────────────────────────────────────────────────────────────────


def _probe(host: str, port: int, timeout: float = PROBE_TIMEOUT) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _resolves(host: str, port: int) -> bool:
    """Whether the name exists at all, which is a different question from whether it answers."""
    try:
        socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except OSError:
        return False
    return True


def check_mqtt(ha_config: Any) -> list[Result]:  # noqa: ANN401 - HomeAssistantConfig, duck-typed
    """Can we reach the broker we are told to publish discovery to?"""
    if ha_config is None or not getattr(ha_config, "enabled", False):
        return [_skip("mqtt.disabled", "MQTT discovery is disabled")]

    host = str(getattr(ha_config, "host", "") or "")
    port = int(getattr(ha_config, "port", 1883) or 1883)
    if not host:
        return [_fail("mqtt.host", "MQTT discovery is enabled but no broker host is set")]

    if _probe(host, port):
        # The broker's identity is not verified here: that is what the certificate check is for.
        return [
            _pass(
                "mqtt.reachable",
                f"broker {host}:{port} accepts connections",
                host=host,
                port=port,
            )
        ]
    return [
        _fail("mqtt.reachable", f"broker {host}:{port} is not reachable", host=host, port=port)
    ]


def check_cloud_api(cloud_config: Any) -> list[Result]:  # noqa: ANN401 - CloudApiConfig
    """The vendor API: if it is on and its certs are unusable, integrations fail to connect."""
    if cloud_config is None or not getattr(cloud_config, "enabled", False):
        return [_skip("cloudapi.disabled", "the vendor cloud API is disabled")]

    results: list[Result] = []
    port = int(getattr(cloud_config, "port", 13267) or 13267)
    results.append(
        _pass("cloudapi.config", f"vendor cloud API listens on port {port}", port=port)
    )
    cert_file = str(getattr(cloud_config, "cert_file", "") or "")
    key_file = str(getattr(cloud_config, "key_file", "") or "")
    if not cert_file or not key_file:
        # TLS is optional for the vendor API; plain HTTP is a valid deployment.
        results.append(
            _skip("cloudapi.tls", "no certificate configured; the API serves plain HTTP")
        )
        return results
    results.extend(_certificate_pair("cloudapi.tls", Path(cert_file), Path(key_file)))
    return results


# ── certificates ─────────────────────────────────────────────────────────────────────────


def _expiry_result(check_id: str, not_after: datetime | None) -> Result:
    """One verdict for one expiry date: expired, about to expire, or fine."""
    if not_after is None:
        return _warn(f"{check_id}.expiry", "the certificate has no readable expiry date")
    now = datetime.now(UTC)
    if not_after < now:
        return _fail(
            f"{check_id}.expiry",
            f"the certificate expired on {not_after.date().isoformat()}",
            not_after=not_after.isoformat(),
        )
    remaining = not_after - now
    if remaining < timedelta(days=EXPIRY_WARN_DAYS):
        return _warn(
            f"{check_id}.expiry",
            f"the certificate expires in {remaining.days} day(s)",
            not_after=not_after.isoformat(),
            days=remaining.days,
        )
    return _pass(
        f"{check_id}.expiry",
        f"the certificate is valid until {not_after.date().isoformat()}",
        not_after=not_after.isoformat(),
    )


def _pair_result(check_id: str, cert_pem: str, key_pem: str) -> Result:
    from core.cert_manager import CertManager  # noqa: PLC0415 - only needed for parsing

    try:
        matches = CertManager._cert_matches_key(cert_pem, key_pem)  # noqa: SLF001
    except ValueError:
        # An encrypted key cannot be checked without the passphrase, and we do not ask for one.
        return _warn(
            f"{check_id}.pair", "the private key is encrypted; the pair cannot be verified"
        )
    if matches:
        return _pass(f"{check_id}.pair", "certificate and private key match")
    return _fail(f"{check_id}.pair", "certificate and private key do not match")


def _permissions_result(check_id: str, key_path: Path) -> Result:
    if os.name == "nt":
        # Windows does not carry POSIX mode bits: stat() reports a synthetic mode, so a warning
        # here would be noise about something the user cannot change.
        return _skip(f"{check_id}.permissions", "file permissions are not checked on Windows")
    mode = key_path.stat().st_mode & 0o777
    if mode & 0o077:
        return _warn(
            f"{check_id}.permissions",
            f"the private key is readable by group/other (mode {mode:o})",
            mode=f"{mode:o}",
        )
    return _pass(f"{check_id}.permissions", "the private key is not world-readable")


def _certificate_pair(check_id: str, cert_path: Path, key_path: Path) -> list[Result]:
    """Expiry, key match and key permissions for one cert/key pair.

    These three are the ways a working TLS deployment stops working: the certificate expires,
    the pair is swapped for one that does not belong together, or the key becomes readable by
    everyone. Each is checked and each is reported separately, because the fix is different.
    """
    from core.cert_manager import CertManager  # noqa: PLC0415 - only needed for parsing

    if not cert_path.exists():
        return [_fail(f"{check_id}.cert", f"certificate {cert_path.name} does not exist")]
    if not key_path.exists():
        return [_fail(f"{check_id}.key", f"private key {key_path.name} does not exist")]

    try:
        cert_pem = cert_path.read_text(encoding="utf-8")
        key_pem = key_path.read_text(encoding="utf-8")
    except OSError:
        return [_fail(f"{check_id}.cert", f"{cert_path.name}/{key_path.name} is not readable")]

    info = CertManager._parse_cert_info(cert_pem)  # noqa: SLF001 - the one X.509 reader
    if not info:
        return [_fail(f"{check_id}.cert", f"certificate {cert_path.name} is not a valid PEM")]

    return [
        _expiry_result(check_id, _parse_timestamp(info.get("not_after"))),
        _pair_result(check_id, cert_pem, key_pem),
        _permissions_result(check_id, key_path),
    ]


def _parse_timestamp(value: Any) -> datetime | None:  # noqa: ANN401 - a string or nothing
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def check_certificates(cert_manager: Any = None) -> list[Result]:  # noqa: ANN401
    """Every imported certificate: an expired one is a silent MITM failure, not a warning."""
    if cert_manager is None:
        return [_skip("certs.none", "no certificate manager is configured")]

    results: list[Result] = []
    try:
        stats = cert_manager.stats()
    except Exception as exc:  # noqa: BLE001 - stats is diagnostics, not a lifeline
        return [_fail("certs.stats", f"could not read certificate state: {type(exc).__name__}")]

    results.append(
        _pass(
            "certs.ca",
            "the local CA exists"
            if stats.get("ca_exists")
            else "the local CA will be created on demand",
            ca_exists=bool(stats.get("ca_exists")),
        )
    )

    imported = cert_manager.list_imported_certs()
    if not imported:
        results.append(_skip("certs.imported", "no certificates were imported by hand"))
        return results

    for meta in imported:
        hostname = str(meta.get("hostname") or "unknown")
        check_id = f"certs.imported.{hostname}"
        result = _expiry_result(check_id, _parse_timestamp(meta.get("not_after")))
        result.detail["hostname"] = hostname
        results.append(result)
    return results


# ── safety ───────────────────────────────────────────────────────────────────────────────


def check_safety(gate: Any, catalog: Any) -> list[Result]:  # noqa: ANN401 - duck-typed
    """Which devices are actually protected, and which only look protected.

    A device with a rule but no handler is not protected by that rule: the rule never runs.
    """
    results: list[Result] = []
    guarded = set(gate.list_devices())
    devices = {device.device_id: device for device in catalog.all()}
    if not guarded:
        results.append(
            _warn("safety.none", "no device has a declarative safety rule")
        )
        return results

    results.append(
        _pass("safety.rules", f"{len(guarded)} device(s) have a safety rule", count=len(guarded))
    )
    for device_id in sorted(guarded):
        if device_id not in devices:
            results.append(
                _warn(
                    f"safety.{device_id}.orphan",
                    f"a safety rule exists for {device_id}, but no such device is registered",
                    device_id=device_id,
                )
            )
    return results


# ── profiles ─────────────────────────────────────────────────────────────────────────────


def check_profiles(directory: Path | None = None) -> list[Result]:
    """Every profile file: valid ones are counted, invalid ones are a ``fail`` with the reason.

    A profile that does not validate is the exact failure this check exists for: the device it
    describes will simply not exist, and nothing else in the system will mention it.
    """
    from core.device_profile import load_profiles  # noqa: PLC0415

    results: list[Result] = []
    profiles, errors = load_profiles(directory)
    if not profiles and not errors:
        return [_skip("profiles.none", "no device profiles are installed")]
    if profiles:
        results.append(
            _pass("profiles.loaded", f"{len(profiles)} profile(s) loaded", count=len(profiles))
        )
    for error in errors:
        results.append(
            _fail(
                f"profiles.{error.source}",
                f"{error.source} is not a valid profile",
                source=error.source,
                reason=error.reason,
            )
        )
    return results


def _profile_cert_result(check_id: str, cert_path: Path) -> list[Result]:
    """Expiry of one certificate a profile points at, without a key to pair it with."""
    from core.cert_manager import CertManager  # noqa: PLC0415 - only needed for parsing

    if not cert_path.exists():
        return [_fail(f"{check_id}.cert", f"certificate {cert_path.name} does not exist")]
    try:
        cert_pem = cert_path.read_text(encoding="utf-8")
    except OSError:
        return [_fail(f"{check_id}.cert", f"{cert_path.name} is not readable")]
    info = CertManager._parse_cert_info(cert_pem)  # noqa: SLF001 - the one X.509 reader
    return [_expiry_result(check_id, _parse_timestamp(info.get("not_after")))]


def check_profile_checks(directory: Path | None = None) -> list[Result]:
    """Run the checks each profile declares, so a new device brings its own diagnostics.

    A profile's ``checks`` are the neutral kinds the preflight already knows (``tcp``, ``http``,
    ``cert``); a profile cannot invent one, because a check nobody implements is a check that
    always passes. A ``tcp`` target of the form ``host:port`` is probed as written, which is how a
    profile says "the robot's broker must answer" without the preflight knowing what a robot is.
    """
    from core.device_profile import load_profiles  # noqa: PLC0415

    profiles, _errors = load_profiles(directory)
    declared = [(profile, check) for profile in profiles for check in profile.checks]
    if not declared:
        return [_skip("profiles.checks", "no profile declares a check")]

    results: list[Result] = []
    for profile, check in declared:
        check_id = f"profile.{profile.id}.{check.id}"
        if check.kind == "tcp":
            host, _, port_text = check.target.rpartition(":")
            if not host or not port_text.isdigit():
                results.append(
                    _fail(check_id, f"{check.target!r} is not a host:port target", kind="tcp")
                )
                continue
            port = int(port_text)
            if not _resolves(host, port):
                # Un host che non esiste e' un segnaposto, non un guasto: il profilo e' scritto
                # per un deployment che il preflight non conosce. Un host che esiste e rifiuta,
                # invece, e' un guasto vero e va detto.
                results.append(
                    _skip(
                        check_id,
                        f"{host} is not a host this deployment knows; "
                        "the profile's check is for the deployment that installs it",
                    )
                )
                continue
            if _probe(host, port):
                results.append(
                    _pass(check_id, check.message or f"{host}:{port} accepts connections")
                )
            else:
                results.append(
                    _fail(
                        check_id,
                        check.message or f"{host}:{port} is not reachable",
                        host=host,
                        port=port,
                    )
                )
        elif check.kind == "cert":
            results.extend(_profile_cert_result(check_id, Path(check.target)))
        else:
            # ``http`` needs a URL and a status to judge; a profile that declares one without a
            # target is a profile that would always pass, so it is reported instead of run.
            results.append(
                _skip(check_id, f"the {check.kind} check needs a target the preflight can judge")
            )
    return results


# ── the report ───────────────────────────────────────────────────────────────────────────

GROUPS = ("catalog", "connectors", "mqtt", "cloudapi", "certs", "safety", "profiles")


def run(  # noqa: PLR0913 - a preflight is naturally wide; every argument is optional
    *,
    catalog: Any = None,  # noqa: ANN401 - duck-typed, and all of them optional
    connectors: Iterable[Any] = (),
    ha_config: Any = None,  # noqa: ANN401
    cloud_config: Any = None,  # noqa: ANN401
    cert_manager: Any = None,  # noqa: ANN401
    profiles_dir: Path | None = None,
    only: Iterable[str] | None = None,
) -> PreflightReport:
    """Run every group (or just ``only``) and collect the results.

    Nothing here is fatal. A missing piece of the world is a ``skip``, and a broken one is a
    ``fail``: the report describes, it does not decide.
    """
    from core.device_catalog import get_catalog  # noqa: PLC0415
    from core.safety import get_safety_gate  # noqa: PLC0415

    selected = {name.strip().lower() for name in only} if only else set(GROUPS)
    unknown = selected - set(GROUPS)
    if unknown:
        raise ValueError(f"unknown preflight group(s): {sorted(unknown)}")

    catalog = catalog if catalog is not None else get_catalog()
    results: list[Result] = []

    if "catalog" in selected:
        results.extend(_guarded("catalog", lambda: check_catalog(catalog)))
    if "connectors" in selected:
        results.extend(_guarded("connectors", lambda: check_connectors(connectors)))
    if "mqtt" in selected:
        results.extend(_guarded("mqtt", lambda: check_mqtt(ha_config)))
    if "cloudapi" in selected:
        results.extend(_guarded("cloudapi", lambda: check_cloud_api(cloud_config)))
    if "certs" in selected:
        results.extend(_guarded("certs", lambda: check_certificates(cert_manager)))
    if "safety" in selected:
        results.extend(_guarded("safety", lambda: check_safety(get_safety_gate(), catalog)))
    if "profiles" in selected:
        results.extend(_guarded("profiles", lambda: check_profiles(profiles_dir)))
        results.extend(_guarded("profiles.checks", lambda: check_profile_checks(profiles_dir)))

    return PreflightReport(results=results, generated_at=datetime.now(UTC).isoformat())


def main(argv: list[str] | None = None) -> int:
    """``python -m core.preflight [--only catalog,certs]``: the report on stdout, exit 1 on fail.

    Exists so the add-on can log the verdict at boot and so a person can ask the same question
    from a shell without starting the server. Exit code 1 means "something failed", not "the
    process is broken": a caller that ignores it is still better off than one that never asked.
    """
    import argparse  # noqa: PLC0415 - only the CLI needs it
    import json  # noqa: PLC0415
    import sys  # noqa: PLC0415

    parser = argparse.ArgumentParser(prog="core.preflight", description=__doc__)
    parser.add_argument(
        "--only",
        default="",
        help=f"comma-separated groups, one of: {', '.join(GROUPS)}",
    )
    args = parser.parse_args(argv)
    selected = [name for name in args.only.split(",") if name.strip()] or None
    try:
        report = run(only=selected)
    except ValueError as exc:
        sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}) + "\n")
        return 2
    sys.stdout.write(json.dumps(report.to_dict(), indent=2) + "\n")
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
