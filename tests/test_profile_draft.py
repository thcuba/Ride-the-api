"""Drafting a candidate device profile: deterministic rules, guarded LLM merge, no writes."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import core.server  # noqa: F401 - rompe un ciclo preesistente del package `core.routes`
from core import device_profile
from core.device_profile import DeviceProfile
from core.llm.prompts import build_profile_draft_prompt
from core.llm.service import LLMDecipherService
from core.profile_draft import draft_profile
from core.routes import homeassistant

if TYPE_CHECKING:
    from pathlib import Path

_MAPPING: dict[str, Any] = {
    "properties": {"2.1": "power", "2.2": "mode", "2.3": "fan_speed", "2.5": "status"},
    "actions": {"2.5": "reset_filter", "2.6": "charge"},
    "enums": {
        "mode": {"0": "off", "1": "auto", "2": "cool"},
        "status": {"0": "idle", "1": "running", "2": "done"},
    },
}


def _envelope(method: str, params: Any = None, request_id: int = 1) -> dict[str, Any]:
    return {"data": {"id": request_id, "method": method, "params": params}}


def _samples() -> list[dict[str, Any]]:
    return [
        {
            "payload": json.dumps(
                _envelope(
                    "properties_changed",
                    [
                        {"siid": 2, "piid": 1, "value": True},
                        {"siid": 2, "piid": 2, "value": 2},
                        {"siid": 2, "piid": 3, "value": 3},
                        {"siid": 2, "piid": 5, "value": 2},
                    ],
                )
            )
        },
        {
            "request": _envelope("set_prop", [{"siid": 2, "piid": 2, "value": 1}]),
            "response": {"data": {"id": 1, "result": [{"siid": 2, "piid": 2, "code": 0}]}},
        },
        {"payload": _envelope("set_properties", [{"siid": 2, "piid": 1, "value": False}])},
        {"payload": _envelope("set_properties", [{"siid": 2, "piid": 3, "value": 3}])},
        {"payload": _envelope("action", {"siid": 2, "aiid": 5, "in": []})},
        {"payload": _envelope("action", {"siid": 2, "aiid": 6, "in": []})},
    ]


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(homeassistant.router)
    return TestClient(app)


@pytest.fixture
def dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    shipped = tmp_path / "shipped"
    installed = tmp_path / "installed"
    shipped.mkdir()
    monkeypatch.setattr(device_profile, "profiles_dir", lambda: shipped)
    monkeypatch.setattr(device_profile, "installed_profiles_dir", lambda: installed)
    return shipped, installed


def test_deterministic_draft_validates_and_exposes_evidence_only() -> None:
    result = draft_profile(
        meta={"id": "demo-draft", "name": "Demo Draft", "vendor": "Acme", "model": "X1"},
        mapping=_MAPPING,
        samples=_samples(),
    )

    assert result["valid"] is True, result["errors"]
    assert result["installed"] is False
    assert result["provenance"]["source"] == "rules"
    assert result["provenance"]["installed"] is False
    draft = result["draft"]
    DeviceProfile.model_validate(draft)
    assert draft["id"] == "demo-draft"
    assert draft["state_map"] == {
        "power": "power",
        "mode": "mode",
        "fan_speed": "fan_speed",
        "status": "status",
    }
    assert draft["commands"]["turn_on"]["handler"] == "set:2:1"
    assert draft["commands"]["turn_off"]["handler"] == "set:2:1"
    assert draft["commands"]["turn_on"]["exempt"] is True
    mode = draft["commands"]["set_mode"]
    assert mode["handler"] == "set:2:2"
    assert mode["deferrable"] is True
    assert mode["safety"]["name"] == "demo-draft-set_mode"
    assert mode["safety"]["choices"] == {"value": ["off", "auto", "cool"]}
    assert draft["commands"]["set_fan_speed"]["safety"]["ranges"] == {"value": [3, 3]}
    reset = draft["commands"]["reset_filter"]
    assert reset["handler"] == "reset_filter"
    assert reset["exempt"] is True
    dock = draft["commands"]["dock"]
    assert dock["handler"] == "charge"
    assert dock["exempt"] is True
    assert "dock_control" in draft["capabilities"]
    assert draft["cycles"]["program_key"] == "mode"
    assert draft["cycles"]["outcome_key"] == "status"
    assert draft["cycles"]["energy_key"] is None
    assert "cycle_history" in draft["capabilities"]
    assert "mode_control" in draft["capabilities"]
    assert "fan_speed_control" in draft["capabilities"]
    assert any("polarity" in warning for warning in result["warnings"])
    assert any("review" in warning.lower() for warning in result["warnings"])


def test_flat_push_samples_are_read_and_unknown_properties_become_warnings() -> None:
    samples = [
        {"payload": {"power": True, "battery": 80, "mystery": 7}},
        {"payload": {"power": True, "battery": 81, "mystery": 8}},
    ]

    result = draft_profile(meta={"id": "flat-demo"}, samples=samples)

    assert result["valid"] is True, result["errors"]
    assert result["draft"]["state_map"] == {"power": "power", "battery": "battery"}
    assert any("mystery" in warning for warning in result["warnings"])


def test_action_only_samples_without_capabilities_fall_back_to_generic() -> None:
    samples = [{"payload": _envelope("action", {"siid": 2, "aiid": 5, "in": []})}]

    result = draft_profile(meta={"id": "action-only"}, mapping=_MAPPING, samples=samples)

    assert result["valid"] is True, result["errors"]
    reset = result["draft"]["commands"]["reset_filter"]
    assert reset["handler"] == "reset_filter"
    assert reset["exempt"] is True
    assert result["draft"]["capabilities"] == ["generic"]
    assert any("generic" in warning for warning in result["warnings"])


def test_empty_or_unrecognised_samples_do_not_produce_a_valid_draft() -> None:
    empty = draft_profile(meta={"id": "nothing"}, samples=[])
    assert empty["valid"] is False
    assert empty["errors"][0]["type"] == "missing_evidence"
    assert empty["errors"][0]["field"] == "state_map"

    junk = draft_profile(meta={"id": "junk"}, samples=[{"payload": "not json"}])
    assert junk["valid"] is False
    assert junk["errors"][0]["type"] == "missing_evidence"
    assert junk["provenance"]["source"] == "none"


def test_non_installable_meta_id_is_slugified_with_a_warning() -> None:
    result = draft_profile(
        meta={"id": "../../Evil Device", "name": "Nice Device"},
        samples=[{"payload": {"power": True}}],
    )

    assert result["valid"] is True, result["errors"]
    assert result["draft"]["id"] == "nice-device"
    assert result["draft"]["name"] == "Nice Device"
    assert any("not installable" in warning for warning in result["warnings"])
    assert ".." not in result["draft"]["id"]


def test_invalid_meta_fields_are_reported_as_validation_errors() -> None:
    result = draft_profile(
        meta={"id": "bad-version", "version": "not a version!", "extra": True},
        samples=[{"payload": {"power": True}}],
    )

    assert result["valid"] is False
    assert result["errors"]
    assert all({"field", "message", "type"} <= set(error) for error in result["errors"])


def test_draft_route_returns_a_proposal_and_never_installs(
    dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _shipped, installed = dirs
    real_install = device_profile.install_profile
    monkeypatch.setattr(
        device_profile,
        "install_profile",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("draft must never install")),
    )
    client = _client()

    response = client.post(
        "/api/ha/profiles/draft",
        json={
            "meta": {"id": "demo-route"},
            "mapping": _MAPPING,
            "samples": _samples(),
        },
    )

    assert response.status_code == 200, response.text  # noqa: PLR2004
    body = response.json()
    assert body["valid"] is True
    assert body["installed"] is False
    assert body["provenance"]["installed"] is False
    assert not installed.exists()

    validate = client.post("/api/ha/profiles/validate", json=body["draft"])
    assert validate.status_code == 200  # noqa: PLR2004
    assert validate.json()["valid"] is True

    monkeypatch.setattr(device_profile, "install_profile", real_install)
    install_dir = installed.parent / "install"
    monkeypatch.setattr(device_profile, "installed_profiles_dir", lambda: install_dir)
    install = client.post("/api/ha/profiles", json=body["draft"])
    assert install.status_code == 200  # noqa: PLR2004
    assert install.json()["installed"] is True
    assert sorted(p.name for p in install_dir.iterdir()) == ["demo-route.json"]


def test_draft_route_rejects_bad_shapes_and_invalid_json() -> None:
    client = _client()
    assert (
        client.post(
            "/api/ha/profiles/draft",
            content=b"not json",
            headers={"content-type": "application/json"},
        ).status_code
        == 400  # noqa: PLR2004
    )
    assert client.post("/api/ha/profiles/draft", json=["list"]).status_code == 400  # noqa: PLR2004
    for payload in (
        {"meta": "x"},
        {"mapping": []},
        {"samples": "x"},
        {"samples": [1]},
        {"use_llm": "yes"},
        {"profile": 3},
    ):
        response = client.post("/api/ha/profiles/draft", json=payload)
        assert response.status_code == 400, payload  # noqa: PLR2004
        assert response.json()["installed"] is False
        assert "Traceback" not in response.text


def test_draft_route_returns_422_for_a_draft_without_evidence() -> None:
    response = _client().post(
        "/api/ha/profiles/draft", json={"meta": {"id": "empty"}, "samples": []}
    )

    assert response.status_code == 422  # noqa: PLR2004
    body = response.json()
    assert body["valid"] is False
    assert body["reason"] == "draft does not validate"
    assert body["installed"] is False
    assert body["errors"][0]["type"] == "missing_evidence"


class _Cfg(SimpleNamespace):
    def register_callback(self, _callback: Any) -> None:
        pass


def _config_manager(*, enabled: bool = True, profiles: dict[str, Any] | None = None) -> Any:
    profile_cfg = _Cfg(
        base_url="http://llm.local/v1",
        api_key="k-test",
        model_id="m",
        prompt_template="",
        enabled=True,
        timeout=5,
        max_retries=0,
    )
    return _Cfg(
        config=_Cfg(
            llm_decipher=_Cfg(
                enabled=enabled,
                default_profile="default",
                profiles=profiles if profiles is not None else {"default": profile_cfg},
            )
        )
    )


def _fake_client(content: str | None = None, *, error: Exception | None = None) -> Any:
    async def create(**_kwargs: Any) -> Any:
        if error is not None:
            raise error
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


def _llm_service(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> LLMDecipherService:
    monkeypatch.setattr("core.llm_decipher.load_llm_settings", lambda: None)
    return LLMDecipherService(config_manager=_config_manager(**kwargs))


@pytest.fixture
def llm_seam(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr("core.server.config_manager", _config_manager(), raising=False)
    monkeypatch.setattr("core.server.llm_decipher_service", None, raising=False)
    return monkeypatch


def test_draft_route_llm_errors_are_safe_and_do_not_leak_provider_text(
    llm_seam: pytest.MonkeyPatch,
) -> None:
    client = _client()
    payload = {"meta": {"id": "demo"}, "samples": [{"payload": {"power": True}}], "use_llm": True}

    not_ready = client.post("/api/ha/profiles/draft", json=payload)
    assert not_ready.status_code == 503  # noqa: PLR2004
    assert not_ready.json()["reason"] == "Service not ready"

    llm_seam.setattr(
        "core.server.llm_decipher_service", _llm_service(llm_seam, enabled=False), raising=False
    )
    disabled = client.post("/api/ha/profiles/draft", json=payload)
    assert disabled.status_code == 409  # noqa: PLR2004
    assert disabled.json()["reason"] == "LLM deciphering is disabled"

    llm_seam.setattr(
        "core.server.llm_decipher_service", _llm_service(llm_seam, profiles={}), raising=False
    )
    no_profiles = client.post("/api/ha/profiles/draft", json=payload)
    assert no_profiles.status_code == 409  # noqa: PLR2004
    assert no_profiles.json()["reason"] == "no enabled LLM profile"

    llm_seam.setattr(
        "core.llm_decipher.AsyncOpenAI",
        lambda **_kw: _fake_client(error=RuntimeError("secret sk-raw-provider-error")),
    )
    llm_seam.setattr("core.server.llm_decipher_service", _llm_service(llm_seam), raising=False)
    failed = client.post("/api/ha/profiles/draft", json=payload)
    assert failed.status_code == 502  # noqa: PLR2004
    assert failed.json()["reason"] == "LLM draft failed"
    assert "sk-raw-provider-error" not in failed.text
    assert "Traceback" not in failed.text

    llm_seam.setattr(
        "core.llm_decipher.AsyncOpenAI", lambda **_kw: _fake_client(content="not json")
    )
    llm_seam.setattr("core.server.llm_decipher_service", _llm_service(llm_seam), raising=False)
    garbage = client.post("/api/ha/profiles/draft", json=payload)
    assert garbage.status_code == 502  # noqa: PLR2004
    assert garbage.json()["reason"] == "LLM returned an unparseable draft"
    assert "Traceback" not in garbage.text


def test_llm_fields_are_merged_only_when_evidence_backed(
    llm_seam: pytest.MonkeyPatch,
) -> None:
    proposal = {
        "name": "LLM Name",
        "vendor": "LLM Vendor",
        "capabilities": ["battery", "made_up_capability"],
        "state_map": {"battery": "battery_level", "humidity": "invented_humidity"},
        "commands": {
            "reset_filter": {"handler": "reset_filter", "exempt": True},
            "set_brightness": {"handler": "set:9:9", "deferrable": True},
            "refresh": {"handler": "not_observed", "deferrable": True},
        },
        "cycles": {"program_key": "mode", "outcome_key": "status", "energy_key": "energy"},
        "unexpected": "field",
    }
    llm_seam.setattr(
        "core.llm_decipher.AsyncOpenAI", lambda **_kw: _fake_client(content=json.dumps(proposal))
    )
    llm_seam.setattr("core.server.llm_decipher_service", _llm_service(llm_seam), raising=False)
    samples = [
        {"payload": _envelope("props", [{"siid": 2, "piid": 1, "value": True}])},
        {"payload": _envelope("props", [{"siid": 2, "piid": 8, "value": 90}])},
        {"payload": _envelope("action", {"siid": 2, "aiid": 5, "in": []})},
    ]
    mapping = {
        "properties": {"2.1": "power", "2.8": "battery_level"},
        "actions": {"2.5": "reset_filter"},
    }

    response = _client().post(
        "/api/ha/profiles/draft",
        json={
            "meta": {"id": "merged"},
            "mapping": mapping,
            "samples": samples,
            "use_llm": True,
        },
    )

    assert response.status_code == 200, response.text  # noqa: PLR2004
    body = response.json()
    draft = body["draft"]
    assert body["provenance"]["source"] == "llm+rules"
    assert body["provenance"]["llm_profile"] == "default"
    assert draft["name"] == "LLM Name"
    assert draft["vendor"] == "LLM Vendor"
    assert draft["state_map"]["battery"] == "battery_level"
    assert "humidity" not in draft["state_map"]
    assert "battery" in draft["capabilities"]
    assert "made_up_capability" not in draft["capabilities"]
    assert draft["commands"]["reset_filter"]["handler"] == "reset_filter"
    assert "refresh" not in draft["commands"]
    assert "set_brightness" not in draft["commands"]
    assert draft.get("cycles") is None
    warnings = " ".join(body["warnings"])
    assert "invented_humidity" in warnings
    assert "made_up_capability" in warnings
    assert "not_observed" in warnings
    assert "unexpected" in warnings


def test_llm_cycles_and_safety_are_sanitised_when_program_keys_are_mapped(
    llm_seam: pytest.MonkeyPatch,
) -> None:
    proposal = {
        "capabilities": ["mode_control"],
        "commands": {
            "set_mode": {
                "handler": "mode_action",
                "deferrable": True,
                "safety": {
                    "name": "custom-rule",
                    "choices": {"value": ["off", "auto"]},
                    "inject": "drop me",
                },
            }
        },
        "cycles": {
            "program_key": "mode",
            "outcome_key": "status",
            "energy_key": "energy",
            "event_kind": "cycle_done",
        },
    }
    llm_seam.setattr(
        "core.llm_decipher.AsyncOpenAI", lambda **_kw: _fake_client(content=json.dumps(proposal))
    )
    llm_seam.setattr("core.server.llm_decipher_service", _llm_service(llm_seam), raising=False)
    mapping = {
        "properties": {"2.2": "mode", "2.5": "status", "2.7": "energy"},
        "actions": {"2.9": "mode_action"},
    }
    samples = [
        {"payload": _envelope("props", [{"siid": 2, "piid": 2, "value": 1}])},
        {"payload": _envelope("props", [{"siid": 2, "piid": 5, "value": 1}])},
        {"payload": _envelope("props", [{"siid": 2, "piid": 7, "value": 4}])},
        {"payload": _envelope("action", {"siid": 2, "aiid": 9, "in": []})},
    ]

    result = draft_profile(
        meta={"id": "cycles-demo"},
        mapping=mapping,
        samples=samples,
        llm_fields=proposal,
        llm_profile="default",
    )

    assert result["valid"] is True, result["errors"]
    draft = result["draft"]
    assert draft["cycles"] == {
        "program_key": "mode",
        "outcome_key": "status",
        "energy_key": "energy",
        "event_kind": "cycle_done",
    }
    safety = draft["commands"]["set_mode"]["safety"]
    assert safety["name"] == "custom-rule"
    assert safety["choices"] == {"value": ["off", "auto"]}
    assert "inject" not in safety
    assert result["provenance"]["llm_fields"] == ["commands", "cycles"]
    assert any("inject" in warning for warning in result["warnings"])


def test_llm_cycles_ignored_when_keys_are_not_mapped() -> None:
    result = draft_profile(
        meta={"id": "cycles-bad"},
        samples=[{"payload": {"power": True}}],
        llm_fields={"cycles": {"program_key": "mode", "outcome_key": "status"}},
    )

    assert result["draft"].get("cycles") is None
    assert any("cycles" in warning and "ignored" in warning for warning in result["warnings"])


def test_llm_safety_name_is_defaulted_when_missing() -> None:
    result = draft_profile(
        meta={"id": "safety-demo"},
        mapping={"actions": {"2.9": "boost_mode"}},
        samples=[{"payload": _envelope("action", {"siid": 2, "aiid": 9, "in": []})}],
        llm_fields={
            "commands": {
                "set_mode": {
                    "handler": "boost_mode",
                    "safety": {"choices": {"value": ["auto", "cool"]}},
                }
            }
        },
    )

    assert result["valid"] is True, result["errors"]
    safety = result["draft"]["commands"]["set_mode"]["safety"]
    assert safety["name"] == "safety-demo-set_mode"
    assert result["draft"]["commands"]["boost_mode"]["safety"] is None


def test_draft_prompt_redacts_secrets_before_sending() -> None:
    prompt = build_profile_draft_prompt(
        {"id": "demo", "password": "hunter2-value", "name": "Demo"},
        {"properties": {"2.1": "power"}, "token": "tok-secret-value"},
        [
            {"payload": json.dumps({"power": True, "serial": "SN-123456", "note": "ok"})},
            {
                "request": json.dumps({"method": "login", "password": "req-secret-value"}),
                "response": "{}",
            },
        ],
        observed=None,
    )

    assert "hunter2-value" not in prompt
    assert "tok-secret-value" not in prompt
    assert "SN-123456" not in prompt
    assert "req-secret-value" not in prompt
    assert "[REDACTED]" in prompt
    assert "CANONICAL STATE KEYS" in prompt
    assert "demo" in prompt


def test_reasoning_ignores_rules_not_in_valid_sample_shapes() -> None:
    result = draft_profile(
        meta={"id": "shapes"},
        samples=[
            {"payload": {"data": {"power": True, "mode": "cool"}}},
            {"payload": {"properties_changed": [{"siid": 2, "piid": 1, "value": True}]}},
        ],
        mapping={"properties": {"2.1": "power"}},
    )

    assert result["draft"]["state_map"]["power"] == "power"
