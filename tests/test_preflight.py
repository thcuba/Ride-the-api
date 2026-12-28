"""Il preflight esiste per il guasto silenzioso: il processo gira, e qualcosa non funziona.

Questi test difendono le due promesse che rendono utile un preflight: che dica la verita' su
cio' che e' rotto, e che non riveli un segreto mentre lo dice. Un preflight che passa sempre e'
peggio di nessun preflight, perche' autorizza a non guardare.
"""

from __future__ import annotations

import json
import os
import socket
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from core import preflight
from core.preflight import (
    EXPIRY_WARN_DAYS,
    PreflightReport,
    Result,
    check_catalog,
    check_cloud_api,
    check_connectors,
    check_mqtt,
    check_profile_checks,
    check_profiles,
    check_safety,
    run,
)

if TYPE_CHECKING:
    from pathlib import Path


class _Device(SimpleNamespace):
    pass


class _Catalog:
    def __init__(self, devices: list[_Device]) -> None:
        self._devices = devices

    def all(self) -> list[_Device]:
        return list(self._devices)

    def get(self, device_id: str) -> _Device | None:
        return next((d for d in self._devices if d.device_id == device_id), None)


def _device(**overrides: Any) -> _Device:
    base = {
        "device_id": "ac",
        "name": "AC",
        "capabilities": ["temperature_control"],
        "command_handler": lambda _c, _v: True,
    }
    return _Device(**{**base, **overrides})


# ── il rapporto ─────────────────────────────────────────────────────────────────────────


def test_an_empty_report_is_ok() -> None:
    assert PreflightReport().ok


def test_one_failure_makes_the_report_not_ok() -> None:
    report = PreflightReport(results=[Result(id="x", ok=False, outcome="fail")])
    assert not report.ok
    assert len(report.failures()) == 1


def test_a_warning_does_not_make_the_report_not_ok() -> None:
    """Un avviso e' una cosa da guardare, non un motivo per rifiutarsi di partire."""
    report = PreflightReport(results=[Result(id="x", ok=True, outcome="warn")])
    assert report.ok
    assert len(report.warnings()) == 1


def test_the_report_counts_what_it_contains() -> None:
    report = PreflightReport(
        results=[
            Result(id="a", ok=True, outcome="pass"),
            Result(id="b", ok=True, outcome="warn"),
            Result(id="c", ok=False, outcome="fail"),
            Result(id="d", ok=True, outcome="skip"),
        ]
    )
    counts = report.to_dict()["counts"]
    assert counts == {"total": 4, "pass": 1, "warn": 1, "fail": 1, "skip": 1}


# ── catalogo ────────────────────────────────────────────────────────────────────────────


def test_an_empty_catalog_is_a_warning_not_a_failure() -> None:
    results = check_catalog(_Catalog([]))
    assert results[0].outcome == "warn"
    assert results[0].id == "catalog.empty"


def test_a_device_with_a_handler_passes() -> None:
    results = check_catalog(_Catalog([_device()]))
    assert [r.outcome for r in results] == ["pass"]


def test_a_device_with_capabilities_but_no_handler_is_flagged() -> None:
    """Un pulsante che non fa niente e' peggio di un pulsante assente."""
    results = check_catalog(_Catalog([_device(command_handler=None)]))
    outcomes = {r.id: r.outcome for r in results}
    assert outcomes["catalog.ac.handler"] == "warn"


# ── connettori ──────────────────────────────────────────────────────────────────────────


class _Connector:
    def __init__(self, name: str, running: bool, error: str | None = None) -> None:
        self._report = SimpleNamespace(
            name=name,
            kind="native",
            running=running,
            devices=["a"],
            last_error=error,
            profile_id="",
        )

    def report(self) -> Any:
        return self._report


def test_a_running_connector_passes() -> None:
    results = check_connectors([_Connector("midea", running=True)])
    assert results[0].outcome == "pass"


def test_a_dead_connector_fails_and_says_why() -> None:
    results = check_connectors([_Connector("midea", running=False, error="boom")])
    assert results[0].outcome == "fail"
    assert results[0].detail["last_error"] == "boom"


def test_no_connectors_is_a_skip_not_a_problem() -> None:
    assert check_connectors([])[0].outcome == "skip"


# ── MQTT ────────────────────────────────────────────────────────────────────────────────


def test_mqtt_disabled_is_a_skip() -> None:
    assert check_mqtt(SimpleNamespace(enabled=False))[0].outcome == "skip"


def test_mqtt_enabled_without_a_host_fails() -> None:
    result = check_mqtt(SimpleNamespace(enabled=True, host="", port=1883))[0]
    assert result.outcome == "fail"
    assert result.id == "mqtt.host"


def test_mqtt_reports_an_unreachable_broker() -> None:
    """Una porta chiusa su localhost e' il caso piu' comune e deve essere un fail, non un crash."""
    port = _closed_port()
    result = check_mqtt(SimpleNamespace(enabled=True, host="127.0.0.1", port=port))[0]
    assert result.outcome == "fail"


def test_mqtt_passes_when_the_broker_accepts() -> None:
    with _listening() as port:
        result = check_mqtt(SimpleNamespace(enabled=True, host="127.0.0.1", port=port))[0]
    assert result.outcome == "pass"


def _closed_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class _listening:
    def __enter__(self) -> int:
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(1)
        return int(self._sock.getsockname()[1])

    def __exit__(self, *_exc: object) -> None:
        self._sock.close()


# ── API vendor ──────────────────────────────────────────────────────────────────────────


def test_the_vendor_api_is_skipped_when_disabled() -> None:
    assert check_cloud_api(SimpleNamespace(enabled=False))[0].outcome == "skip"


def test_the_vendor_api_without_tls_is_a_skip() -> None:
    results = check_cloud_api(SimpleNamespace(enabled=True, port=13267, cert_file="", key_file=""))
    assert [r.outcome for r in results] == ["pass", "skip"]


# ── certificati ─────────────────────────────────────────────────────────────────────────


def _make_cert(tmp_path: Path, *, days: int) -> tuple[Path, Path]:
    """A real self-signed pair, so the checks are exercised against real X.509."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test.local")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=days))
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    key_path.chmod(0o600)
    return cert_path, key_path


def test_a_valid_pair_passes_every_check(tmp_path: Path) -> None:
    cert_path, key_path = _make_cert(tmp_path, days=365)
    results = preflight._certificate_pair("tls", cert_path, key_path)
    # The permissions check is a skip on Windows (no POSIX mode bits) and a pass elsewhere.
    expected = "skip" if os.name == "nt" else "pass"
    assert [r.outcome for r in results] == ["pass", "pass", expected]


def test_an_expired_certificate_is_a_failure(tmp_path: Path) -> None:
    """Un certificato scaduto e' un guasto silenzioso: il MITM smette, e nessuno lo dice."""
    cert_path, key_path = _make_cert(tmp_path, days=-1)
    results = preflight._certificate_pair("tls", cert_path, key_path)
    expiry = next(r for r in results if r.id.endswith(".expiry"))
    assert expiry.outcome == "fail"


def test_a_certificate_about_to_expire_is_a_warning(tmp_path: Path) -> None:
    cert_path, key_path = _make_cert(tmp_path, days=EXPIRY_WARN_DAYS - 5)
    results = preflight._certificate_pair("tls", cert_path, key_path)
    expiry = next(r for r in results if r.id.endswith(".expiry"))
    assert expiry.outcome == "warn"


def test_a_missing_certificate_fails_without_raising(tmp_path: Path) -> None:
    results = preflight._certificate_pair("tls", tmp_path / "nope.pem", tmp_path / "key.pem")
    assert results[0].outcome == "fail"


def test_a_certificate_and_key_that_do_not_belong_together_fail(tmp_path: Path) -> None:
    """Il caso peggiore: due file validi, presi da due certificati diversi."""
    first = tmp_path / "a"
    first.mkdir()
    cert_path, _ = _make_cert(first, days=365)
    second = tmp_path / "b"
    second.mkdir()
    _, key_path = _make_cert(second, days=365)
    results = preflight._certificate_pair("tls", cert_path, key_path)
    pair = next(r for r in results if r.id.endswith(".pair"))
    assert pair.outcome == "fail"


def test_a_world_readable_key_is_a_warning(tmp_path: Path) -> None:
    cert_path, key_path = _make_cert(tmp_path, days=365)
    key_path.chmod(0o644)
    results = preflight._certificate_pair("tls", cert_path, key_path)
    permissions = next(r for r in results if r.id.endswith(".permissions"))
    # On Windows the mode bits are synthetic, so the check skips rather than crying wolf.
    assert permissions.outcome in {"skip", "warn"}


# ── sicurezza dichiarativa ──────────────────────────────────────────────────────────────


class _Gate:
    def __init__(self, devices: list[str]) -> None:
        self._devices = devices

    def list_devices(self) -> list[str]:
        return list(self._devices)


def test_no_rules_is_a_warning() -> None:
    assert check_safety(_Gate([]), _Catalog([]))[0].outcome == "warn"


def test_a_rule_for_a_device_that_does_not_exist_is_flagged() -> None:
    results = check_safety(_Gate(["ghost"]), _Catalog([]))
    outcomes = {r.id: r.outcome for r in results}
    assert outcomes["safety.ghost.orphan"] == "warn"


# ── profili ────────────────────────────────────────────────────────────────────────────


def test_no_profiles_is_a_skip(tmp_path: Path) -> None:
    assert check_profiles(tmp_path)[0].outcome == "skip"


def test_an_invalid_profile_is_a_failure_with_the_reason(tmp_path: Path) -> None:
    """Il dispositivo che il profilo descrive non esistera': nessun altro lo dira'."""
    (tmp_path / "bad.json").write_text("{not json", encoding="utf-8")
    results = check_profiles(tmp_path)
    failures = [r for r in results if r.outcome == "fail"]
    assert failures
    assert failures[0].detail["source"] == "bad.json"


def _profile_with_check(tmp_path: Path, target: str) -> Path:
    (tmp_path / "probe.json").write_text(
        json.dumps(
            {
                "id": "probe",
                "version": "1.0.0",
                "name": "Probe",
                "connector": "midea",
                "capabilities": ["temperature_control"],
                "checks": [{"id": "broker", "kind": "tcp", "target": target}],
            }
        ),
        encoding="utf-8",
    )
    return tmp_path


def test_a_profile_check_on_an_unknown_host_is_a_skip(tmp_path: Path) -> None:
    """Un host che non esiste e' un segnaposto, non un guasto.

    Il profilo e' scritto per un deployment che il preflight non conosce: dire ``fail`` qui
    renderebbe il preflight inutilizzabile in ogni installazione tranne una.
    """
    directory = _profile_with_check(tmp_path, "no-such-host.invalid:19974")
    results = check_profile_checks(directory)
    assert [r.outcome for r in results] == ["skip"]


def test_a_profile_check_on_a_host_that_refuses_is_a_failure(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Un host che esiste e rifiuta e' un guasto vero, e va detto."""
    monkeypatch.setattr("core.preflight._resolves", lambda _host, _port: True)
    monkeypatch.setattr("core.preflight._probe", lambda _host, _port: False)
    directory = _profile_with_check(tmp_path, "127.0.0.1:19974")
    results = check_profile_checks(directory)
    assert [r.outcome for r in results] == ["fail"]
    assert results[0].detail["port"] == 19974  # noqa: PLR2004


# ── il rapporto completo ───────────────────────────────────────────────────────────────


def test_run_only_runs_the_groups_asked_for(tmp_path: Path) -> None:
    report = run(only=["profiles"], profiles_dir=tmp_path, catalog=_Catalog([]))
    assert all(r.id.startswith("profiles") for r in report.results)


def test_run_refuses_an_unknown_group() -> None:
    with pytest.raises(ValueError, match="unknown preflight group"):
        run(only=["telepathy"], catalog=_Catalog([]))


def test_a_group_that_crashes_becomes_a_failure_not_an_exception() -> None:
    """Un preflight che muore mentre controlla e' indistinguibile da uno sano."""

    class _Broken:
        def all(self) -> list[Any]:
            raise RuntimeError("secret-token-abc")

    report = run(only=["catalog"], catalog=_Broken())
    assert not report.ok
    assert report.failures()[0].outcome == "fail"
    # Il tipo dell'eccezione si puo' dire; il messaggio no: puo' contenere un segreto.
    assert "secret-token-abc" not in str(report.to_dict())


def test_no_result_carries_a_credential() -> None:
    """Una diagnostica non e' un deposito di segreti: nessun dettaglio deve contenerli."""
    ha = SimpleNamespace(enabled=True, host="", port=1883, password="s3gr3t0", username="u")
    report = run(only=["mqtt"], ha_config=ha, catalog=_Catalog([]))
    assert "s3gr3t0" not in str(report.to_dict())


def test_the_report_serialises_to_plain_json() -> None:
    report = run(only=["catalog"], catalog=_Catalog([_device()]))
    assert json.loads(json.dumps(report.to_dict()))["ok"] is True
