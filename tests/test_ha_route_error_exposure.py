"""Le rotte ``/api/ha/*`` non devono rimandare all'esterno il testo di un'eccezione.

CodeQL (py/stack-trace-exposure, #3818 #3819) segnalava due punti: il ``ValueError`` del preflight
e il ``str(exc)`` della validazione di un profilo. Il testo di un'eccezione imprevista puo' portare
path del filesystem, host:porta e talvolta credenziali in un URL — e quei payload li legge il
consumatore esterno (HA, un webhook). Cio' che serve a chi chiama resta: *quale* gruppo non esiste,
*quale* campo del profilo e' sbagliato.

Un difetto interno, pero', non e' una risposta di validazione: quello finisce nel log e la risposta
dice solo che la cosa e' esplosa.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import core.server  # noqa: F401  rompe un ciclo preesistente del package `core.routes`
from core.device_profile import DeviceProfile
from core.routes import homeassistant

PROFILE_DIR = Path(__file__).resolve().parent.parent / "core" / "device_profiles"


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(homeassistant.router)
    return TestClient(app)


class _Report:
    def to_dict(self) -> dict:
        return {"ok": True, "results": []}


@pytest.fixture
def running_server(monkeypatch: pytest.MonkeyPatch):
    """``server`` e ``preflight.run`` finti: si prova la rotta, non il preflight."""
    monkeypatch.setattr(
        "core.server.config_manager",
        SimpleNamespace(config=SimpleNamespace(homeassistant=None, cloud_api=None)),
        raising=False,
    )
    monkeypatch.setattr("core.preflight.run", lambda **_: _Report())


def test_unknown_preflight_group_is_reported_as_data(running_server) -> None:  # noqa: ARG001
    response = _client().get("/api/ha/preflight", params={"only": "mqtt,bogus"})

    assert response.status_code == 400  # noqa: PLR2004
    body = response.json()
    assert body["error"] == "unknown preflight group(s)"
    assert body["unknown"] == ["bogus"]
    assert "mqtt" in body["valid_groups"]


def test_preflight_group_names_stay_case_insensitive(running_server) -> None:  # noqa: ARG001
    """Il gruppo si scrive anche maiuscolo: la whitelist non deve cambiare il contratto."""
    response = _client().get("/api/ha/preflight", params={"only": "MQTT"})

    assert response.status_code == 200  # noqa: PLR2004


def test_unexpected_preflight_failure_does_not_leak(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "core.server.config_manager",
        SimpleNamespace(config=SimpleNamespace(homeassistant=None, cloud_api=None)),
        raising=False,
    )

    def _boom(**_):
        raise ValueError("failed reading /config/secret/token.txt on 10.0.0.5:8911")

    monkeypatch.setattr("core.preflight.run", _boom)

    response = _client().get("/api/ha/preflight", params={"only": "mqtt"})

    assert response.status_code == 400  # noqa: PLR2004
    assert response.json() == {"error": "invalid preflight request"}


def test_invalid_profile_answers_with_fields_not_exception_text() -> None:
    response = _client().post("/api/ha/profiles/validate", json={"id": "has space", "name": "x"})

    assert response.status_code == 422  # noqa: PLR2004
    body = response.json()
    assert body["valid"] is False
    assert body["reason"] == "profile does not validate"
    assert body["errors"], "un campo sbagliato deve dire quale"
    fields = {error["field"] for error in body["errors"]}
    assert "id" in fields
    # Nel payload non finiscono ne' il testo dell'eccezione ne' i link alla documentazione
    # di pydantic, che e' il modo in cui CodeQL riconosce la fuga.
    dumped = json.dumps(body)
    assert "Traceback" not in dumped
    assert "pydantic.dev" not in dumped


def test_valid_profile_still_validates() -> None:
    profile = json.loads((PROFILE_DIR / "mova-dreame.json").read_text())

    response = _client().post("/api/ha/profiles/validate", json=profile)

    assert response.status_code == 200  # noqa: PLR2004
    assert response.json()["valid"] is True


def test_a_bug_in_validation_is_not_a_validation_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(cls, _body):  # noqa: ANN001, ANN202, ARG001
        raise RuntimeError("boom while reading /config/certs/ca.key")

    monkeypatch.setattr(DeviceProfile, "model_validate", classmethod(_boom))

    response = _client().post("/api/ha/profiles/validate", json={"id": "x"})

    assert response.status_code == 500  # noqa: PLR2004
    assert response.json() == {"valid": False, "reason": "profile validation failed"}
