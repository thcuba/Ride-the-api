"""Reviewed profile install: explicit, validated, local, and never a download."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import core.server  # noqa: F401 - rompe un ciclo preesistente del package `core.routes`
from core import device_profile
from core.device_profile import DeviceProfile, install_profile, load_profiles
from core.routes import homeassistant

if TYPE_CHECKING:
    from pathlib import Path


def _body(profile_id: str = "demo-device", version: str = "1.0.0", **extra: Any) -> dict:
    return {
        "id": profile_id,
        "version": version,
        "name": "Demo",
        "connector": "demo",
        "capabilities": ["temperature_control"],
        "state_map": {"power": "on"},
        **extra,
    }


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


def test_install_writes_a_validated_profile_that_load_profiles_reads(
    dirs: tuple[Path, Path],
) -> None:
    _shipped, installed = dirs
    profile = DeviceProfile.model_validate(_body(version="2.0"))

    result = install_profile(profile)

    assert result["id"] == "demo-device"
    assert result["replaced"] is False
    assert (installed / "demo-device.json").is_file()
    profiles, errors = load_profiles()
    assert errors == []
    assert [p.version for p in profiles] == ["2.0"]


def test_installing_again_replaces_and_reports_the_previous_version(
    dirs: tuple[Path, Path],
) -> None:
    _shipped, installed = dirs
    install_profile(DeviceProfile.model_validate(_body(version="1.0")))

    result = install_profile(DeviceProfile.model_validate(_body(version="1.1")))

    assert result["replaced"] is True
    assert result["previous_version"] == "1.0"
    assert result["version"] == "1.1"
    assert sorted(p.name for p in installed.iterdir()) == ["demo-device.json"]


def test_an_installed_profile_overrides_a_shipped_one_with_the_same_id(
    dirs: tuple[Path, Path],
) -> None:
    shipped, _installed = dirs
    (shipped / "demo-device.json").write_text(
        '{"id":"demo-device","version":"0.1","connector":"demo"}', encoding="utf-8"
    )
    install_profile(DeviceProfile.model_validate(_body(version="1.0")))

    profiles, errors = load_profiles()

    assert errors == []
    assert [(p.id, p.version) for p in profiles] == [("demo-device", "1.0")]


def test_an_id_that_could_escape_the_directory_is_refused(dirs: tuple[Path, Path]) -> None:
    _shipped, installed = dirs
    profile = DeviceProfile.model_validate(_body(profile_id="../escape"))

    with pytest.raises(ValueError, match="not installable"):
        install_profile(profile)
    assert not installed.exists()


def test_the_install_route_writes_the_profile(dirs: tuple[Path, Path]) -> None:
    _shipped, installed = dirs
    response = _client().post("/api/ha/profiles", json=_body())

    assert response.status_code == 200  # noqa: PLR2004
    body = response.json()
    assert body["installed"] is True
    assert body["id"] == "demo-device"
    assert (installed / "demo-device.json").is_file()


def test_the_install_route_refuses_an_invalid_profile_without_writing(
    dirs: tuple[Path, Path],
) -> None:
    _shipped, installed = dirs
    response = _client().post("/api/ha/profiles", json={"id": "has space", "version": "1"})

    assert response.status_code == 422  # noqa: PLR2004
    assert response.json()["valid"] is False
    assert not installed.exists()


def test_the_install_route_refuses_to_fetch_from_a_url(dirs: tuple[Path, Path]) -> None:
    _shipped, installed = dirs
    response = _client().post(
        "/api/ha/profiles", json=_body(url="https://example.invalid/profile.json")
    )

    assert response.status_code == 422  # noqa: PLR2004
    assert not installed.exists()


def test_the_install_route_refuses_a_non_json_body(dirs: tuple[Path, Path]) -> None:
    _shipped, _installed = dirs
    response = _client().post(
        "/api/ha/profiles", content=b"not json", headers={"content-type": "application/json"}
    )

    assert response.status_code == 400  # noqa: PLR2004
