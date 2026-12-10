# ruff: noqa: PLR2004 — gli id e i valori sono fixture di protocollo.
"""The contract between ride-the-api and anything that consumes it.

What matters here is that the catalog says what it knows and nothing more: capabilities are the
device's promises, state is what it last reported, and a command either goes through a handler or
is refused. A consumer must never be able to believe a command was sent when it was not.
"""

from __future__ import annotations

import json
from pathlib import Path  # noqa: TC003 — usato a runtime come type di fixture
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

# Importare `core.routes` da solo inciampa in un ciclo pre-esistente (resilience): passare da
# core.server mette il package nell'ordine giusto, come in produzione.
import core.server  # noqa: F401, E402
from adapters.base.models import DeviceCapability
from core.device_catalog import CommandOutcome, DeviceCatalog, configure_catalog, get_catalog
from core.routes.homeassistant import router  # noqa: E402


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


@pytest.fixture(autouse=True)
def _fresh_catalog(tmp_path: Path) -> None:
    """Ogni test parte da un catalogo vuoto e isolato."""
    configure_catalog(tmp_path / "catalog.json")


def test_a_device_is_registered_with_its_promises() -> None:
    device = get_catalog().upsert(
        "852498922",
        name="MOVA E30 Ultra",
        model="dreame.vacuum.r2427a",
        protocol="mqtt-json",
        capabilities=["fan_speed_control", "mode_control"],
    )
    assert device.supports(DeviceCapability.FAN_SPEED_CONTROL)
    assert not device.supports(DeviceCapability.TEMPERATURE_CONTROL)


def test_an_unknown_capability_is_ignored_not_stored() -> None:
    """Una capability inventata produrrebbe un'entità che nessuno sa pilotare."""
    device = get_catalog().upsert("d1", capabilities=["mode_control", "antigravity"])
    assert device.to_dict()["capabilities"] == ["mode_control"]


def test_state_changes_report_whether_anything_changed() -> None:
    get_catalog().upsert("d1")
    assert get_catalog().update_state("d1", battery_level=100) is True
    assert get_catalog().update_state("d1", battery_level=100) is False
    assert get_catalog().get("d1").state["battery_level"] == 100


def test_identity_survives_a_restart_but_state_does_not(tmp_path: Path) -> None:
    """Una batteria di dieci minuti fa è peggio di nessuna batteria."""
    get_catalog().upsert("d1", name="Lavatrice", capabilities=["mode_control"])
    get_catalog().update_state("d1", battery_level=55)

    reloaded = DeviceCatalog(tmp_path / "catalog.json")
    device = reloaded.get("d1")
    assert device is not None
    assert device.name == "Lavatrice"
    assert device.to_dict()["capabilities"] == ["mode_control"]
    assert device.state == {}


def test_a_command_without_a_handler_is_refused_not_pretended() -> None:
    get_catalog().upsert("d1", capabilities=["mode_control"])
    outcome, message = get_catalog().command("d1", "start")
    assert outcome is CommandOutcome.NO_HANDLER
    assert "handler" in message


def test_a_command_reaches_the_handler_the_adapter_installed() -> None:
    received: list[tuple[str, Any]] = []

    def handler(command: str, value: Any) -> bool:
        received.append((command, value))
        return True

    get_catalog().upsert("d1", command_handler=handler)
    assert get_catalog().command("d1", "set_mode", "eco") == (CommandOutcome.OK, "sent")
    assert received == [("set_mode", "eco")]


def test_a_failing_handler_does_not_crash_the_caller() -> None:
    def handler(_command: str, _value: Any) -> bool:
        raise RuntimeError("device busy")

    get_catalog().upsert("d1", command_handler=handler)
    outcome, message = get_catalog().command("d1", "start")
    assert outcome is CommandOutcome.ERROR
    assert "busy" in message


# ── the API a consumer reads ─────────────────────────────────────────────────────────────


def test_devices_endpoint_lists_capabilities_and_state() -> None:
    get_catalog().upsert("d1", name="Lavatrice", capabilities=["mode_control"])
    get_catalog().update_state("d1", mode="eco")
    body = _client().get("/api/ha/devices").json()
    assert body["count"] == 1
    device = body["devices"][0]
    assert device["name"] == "Lavatrice"
    assert device["capabilities"] == ["mode_control"]
    assert device["state"]["mode"] == "eco"
    assert device["has_command_handler"] is False


def test_capabilities_endpoint_says_what_is_in_use() -> None:
    get_catalog().upsert("d1", capabilities=["mode_control"])
    get_catalog().upsert("d2", capabilities=["mode_control", "fan_speed_control"])
    body = _client().get("/api/ha/capabilities").json()
    assert body["capabilities"]["mode_control"] == ["d1", "d2"]
    assert body["capabilities"]["fan_speed_control"] == ["d2"]


def test_command_endpoint_reports_failure_with_a_conflict() -> None:
    get_catalog().upsert("d1")
    response = _client().post("/api/ha/devices/d1/command", json={"command": "start"})
    assert response.status_code == 409
    assert response.json()["success"] is False


def test_command_endpoint_sends_when_a_handler_exists() -> None:
    seen: list[str] = []
    get_catalog().upsert("d1", command_handler=lambda command, _value: seen.append(command) or True)
    response = _client().post("/api/ha/devices/d1/command", json={"command": "start"})
    assert response.status_code == 200
    assert seen == ["start"]


def test_command_without_a_command_field_is_a_bad_request() -> None:
    get_catalog().upsert("d1")
    assert _client().post("/api/ha/devices/d1/command", json={}).status_code == 400


def test_unknown_device_is_a_404_everywhere() -> None:
    client = _client()
    assert client.get("/api/ha/devices/nope").status_code == 404
    assert client.post("/api/ha/devices/nope/command", json={"command": "start"}).status_code == 404


def test_the_snapshot_is_json_serialisable() -> None:
    """Un consumatore riceve JSON, non oggetti Python."""
    get_catalog().upsert("d1", name="N", capabilities=["mode_control"])
    get_catalog().update_state("d1", temperature=21.5)
    body: dict[str, Any] = _client().get("/api/ha/devices").json()
    assert json.loads(json.dumps(body))["devices"][0]["state"]["temperature"] == 21.5


def test_the_process_catalog_is_the_one_the_api_reads(tmp_path: Path) -> None:
    """Le rotte leggono il catalogo di processo: se non fosse lo stesso, l'API sarebbe vuota."""
    configure_catalog(tmp_path / "c.json")
    get_catalog().upsert("abc", name="Dispositivo")
    assert _client().get("/api/ha/devices/abc").json()["name"] == "Dispositivo"
