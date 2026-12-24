"""L'integrazione che vive in questo repo.

Si prova qui tutto cio' che non richiede Home Assistant.
Il caricamento dentro HA va provato dentro HA.

Qui si verifica cio' che, se sbagliato, rende ogni entita' sbagliata: la traduzione del
vocabolario e la struttura del pacchetto.
"""

from __future__ import annotations

import importlib.util
import json
import struct
from pathlib import Path
from typing import Any

import pytest
import yaml

from core.entity_model import SUPPORTED_PLATFORMS

REPO_ROOT = Path(__file__).resolve().parent.parent
INTEGRATION = REPO_ROOT / "custom_components" / "ride_the_api"
HAOS_ADDON = REPO_ROOT / "deploy" / "haos"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MIN_ICON_SIZE = 128  # dimensione consigliata da Home Assistant per le icone


def _png_size(path: Path) -> tuple[int, int]:
    data = path.read_bytes()
    assert data.startswith(PNG_SIGNATURE)
    assert data[12:16] == b"IHDR"
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(f"ride_{name}", INTEGRATION / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def mapping() -> Any:
    return _load("mapping")


@pytest.fixture(scope="module")
def manifest() -> dict[str, Any]:
    return json.loads((INTEGRATION / "manifest.json").read_text())


def test_the_package_lives_inside_the_repository() -> None:
    """L'integrazione sta in questo repo: un solo progetto da mantenere, non due."""
    assert INTEGRATION.is_dir()
    assert (INTEGRATION / "manifest.json").is_file()
    assert (INTEGRATION.parent.name) == "custom_components"


def test_the_manifest_is_what_home_assistant_needs(manifest: dict[str, Any]) -> None:
    assert manifest["domain"] == "ride_the_api"
    assert manifest["config_flow"] is True
    assert manifest["iot_class"] == "local_polling"
    assert manifest["version"]
    # nessuna dipendenza esterna: aiohttp e voluptuous sono gia' in Home Assistant
    assert manifest["requirements"] == []


def test_hacs_finds_the_local_brand_icon(manifest: dict[str, Any]) -> None:
    """HACS cerca ``brand/icon.png`` nel componente prima di ripiegare sul repo brands."""
    icon = INTEGRATION / "brand" / "icon.png"
    width, height = _png_size(icon)
    assert width == height
    assert width >= MIN_ICON_SIZE
    assert manifest["domain"] == "ride_the_api"


def test_the_haos_repository_metadata_sits_at_the_repository_root() -> None:
    """Supervisor valida solo il ``repository.yaml`` nella radice del repo git."""
    metadata = yaml.safe_load((REPO_ROOT / "repository.yaml").read_text(encoding="utf-8"))
    assert isinstance(metadata, dict)
    assert metadata["name"] == "Ride-the-API Add-ons"
    assert metadata["url"] == "https://github.com/thcuba/Ride-the-api"
    assert not (HAOS_ADDON / "repository.yaml").exists()


def test_the_haos_addon_has_an_icon_beside_its_config() -> None:
    """Supervisor legge ``icon.png`` dalla cartella che contiene ``config.yaml``."""
    config = yaml.safe_load((HAOS_ADDON / "config.yaml").read_text(encoding="utf-8"))
    assert config["slug"] == "ride_the_api"
    width, height = _png_size(HAOS_ADDON / "icon.png")
    assert width == height
    assert width >= MIN_ICON_SIZE


def test_every_platform_named_in_the_setup_exists() -> None:
    source = (INTEGRATION / "__init__.py").read_text()
    for platform in (
        "climate",
        "sensor",
        "vacuum",
        "binary_sensor",
        "button",
        "cover",
        "fan",
        "light",
        "switch",
        "event",
    ):
        assert f"Platform.{platform.upper()}" in source
        assert (INTEGRATION / f"{platform}.py").is_file()


def test_the_platforms_are_the_ones_the_hub_can_describe() -> None:
    """Ogni piattaforma qui deve corrispondere a una che ``core/entity_model.py`` sa produrre.

    Se il hub smette di emettere una piattaforma, l'entita' qui non comparirebbe mai: meglio
    accorgersene in un test che a integrazione installata.
    """
    source = (INTEGRATION / "__init__.py").read_text()
    for platform in SUPPORTED_PLATFORMS:
        if platform in {"media_player", "lock", "camera"}:
            continue  # il hub li descrive, l'integrazione non li implementa ancora
        assert f"Platform.{platform.upper()}" in source


def test_the_event_platform_declares_the_type_the_hub_emits() -> None:
    """Un'entita' ``event`` con un tipo che il hub non emette non scatterebbe mai.

    Il tipo vive in due posti — ``core/entity_model.py`` lo dichiara, il catalogo lo emette — e
    l'integrazione deve aspettarsi lo stesso, altrimenti il ciclo finito resta invisibile.
    """
    source = (INTEGRATION / "event.py").read_text()
    assert "cycle_done" in source
    assert "event_types" in source


def test_the_send_command_service_is_registered() -> None:
    """Senza il servizio, un dispositivo con capability note ma senza piattaforma e' muto."""
    source = (INTEGRATION / "__init__.py").read_text()
    assert "async_setup_services" in source
    assert (INTEGRATION / "services.py").is_file()
    assert (INTEGRATION / "services.yaml").is_file()
    const = _load("const")
    assert const.SERVICE_SEND_COMMAND == "send_command"
    assert const.ATTR_DEVICE_ID == "device_id"
    assert const.ATTR_COMMAND == "command"
    assert const.ATTR_PARAMS == "params"


def test_the_translations_cover_every_string_the_config_flow_uses() -> None:
    strings = json.loads((INTEGRATION / "strings.json").read_text())
    for language in ("it", "en"):
        translated = json.loads((INTEGRATION / "translations" / f"{language}.json").read_text())
        assert translated.keys() == strings.keys()
        assert "user" in translated["config"]["step"]


def test_a_known_state_becomes_a_home_assistant_activity(mapping: Any) -> None:
    assert mapping.activity_for("idle") == "IDLE"
    assert mapping.activity_for("cleaning") == "CLEANING"
    assert mapping.activity_for("DOCKED") == "DOCKED"


def test_an_unknown_state_is_not_invented(mapping: Any) -> None:
    """Uno stato sconosciuto non deve diventare 'idle': meglio niente che uno stato falso."""
    assert mapping.activity_for("teleporting") is None
    assert mapping.activity_for(None) is None


def test_the_battery_is_clamped_to_what_home_assistant_accepts(mapping: Any) -> None:
    full = 100
    assert mapping.battery_level({"battery_level": full}) == full
    assert mapping.battery_level({"battery_level": 130}) == full
    assert mapping.battery_level({"battery_level": -5}) == 0
    assert mapping.battery_level({"battery_level": None}) is None
    assert mapping.battery_level({"battery_level": True}) is None


def test_a_device_without_a_name_still_gets_one(mapping: Any) -> None:
    assert mapping.device_name({"device_id": "852498922", "name": ""}) == "852498922"


def test_the_commands_are_the_ones_the_catalog_handlers_understand(mapping: Any) -> None:
    """Parole nuove qui vorrebbero dire due vocabolari da tenere allineati."""
    assert set(mapping.COMMANDS_CLEANING) == {"start", "pause", "stop", "return_to_base"}


def test_an_unknown_hvac_mode_is_not_invented(mapping: Any) -> None:
    assert mapping.hvac_mode_for({"mode": "cool"}) == "cool"
    assert mapping.hvac_mode_for({"mode": "HEAT"}) == "heat"
    assert mapping.hvac_mode_for({"mode": "turbo"}) is None
    assert mapping.hvac_mode_for({}) is None


def test_the_declared_modes_win_over_the_default_assumption(mapping: Any) -> None:
    """Se un connettore dichiara i suoi modi, quelli valgono: non tutti sanno fare il caldo."""
    declared = mapping.supported_hvac_modes({"hvac_modes": ["cool", "dry", "nonsense"]})
    assert declared == ["cool", "dry"]
    assert mapping.supported_hvac_modes({}) == list(mapping.HVAC_MODES)


def test_the_declared_swing_modes_win_over_the_default_assumption(mapping: Any) -> None:
    """Un clima che dichiara le sue oscillazioni non va ridotto alle quattro di sempre."""
    assert mapping.supported_swing_modes({"swing_modes": ["off", "vertical"]}) == [
        "off",
        "vertical",
    ]
    assert mapping.supported_swing_modes({}) == list(mapping.SWING_MODES)
    assert mapping.supported_swing_modes({"swing_modes": []}) == list(mapping.SWING_MODES)
    assert mapping.supported_swing_modes({"swing_modes": "vertical"}) == list(mapping.SWING_MODES)


def test_the_declared_fan_modes_win_over_the_default_assumption(mapping: Any) -> None:
    """Le velocita' del connettore valgono, sotto il nome nuovo o sotto quello storico."""
    assert mapping.supported_fan_modes({"fan_modes": ["auto", "turbo"]}) == ["auto", "turbo"]
    assert mapping.supported_fan_modes({"fan_speed_list": ["quiet", "strong"]}) == [
        "quiet",
        "strong",
    ]
    assert mapping.supported_fan_modes({}) == list(mapping.FAN_MODES)


def test_the_climate_entity_asks_the_mapping_for_its_modes() -> None:
    """Le due liste non tornano scritte a mano nel componente: le da' il mapping."""
    source = (INTEGRATION / "climate.py").read_text()
    assert "supported_swing_modes(" in source
    assert "supported_fan_modes(" in source
    assert '"off", "vertical", "horizontal", "both"' not in source
    assert '"auto", "low", "medium", "high"' not in source


def test_a_temperature_outside_the_sane_range_is_clamped(mapping: Any) -> None:
    """Fuori da 16-30 l'utente sta sbagliando stanza, non impostando un valore."""
    wanted = 22.0
    assert mapping.target_temperature({"target_temperature": wanted}) == wanted
    assert mapping.target_temperature({"target_temperature": 45}) == mapping.MAX_TEMP
    assert mapping.target_temperature({"target_temperature": 2}) == mapping.MIN_TEMP
    assert mapping.target_temperature({}) is None
    assert mapping.target_temperature({"target_temperature": True}) is None


def test_the_current_temperature_is_read_where_the_catalog_puts_it(mapping: Any) -> None:
    indoor = 21.5
    assert mapping.current_temperature({"temp_current": indoor}) == indoor
    # I nomi vecchi restano letti: una config gia' scritta non deve diventare un'entita' muta.
    assert mapping.current_temperature({"indoor_temperature": indoor}) == indoor
    other = 19.0
    assert mapping.current_temperature({"current_temperature": other}) == other
    assert mapping.current_temperature({}) is None


def test_the_target_temperature_is_read_where_the_catalog_puts_it(mapping: Any) -> None:
    wanted = 22.0
    assert mapping.target_temperature({"temp_target": wanted}) == wanted
    assert mapping.target_temperature({"target_temperature": wanted}) == wanted
    assert mapping.target_temperature({"temp_target": 45}) == mapping.MAX_TEMP


def test_power_is_only_on_when_the_catalog_says_so(mapping: Any) -> None:
    assert mapping.is_on({"power": True}) is True
    assert mapping.is_on({"power": False}) is False
    assert mapping.is_on({"on_off": True}) is True
    assert mapping.is_on({}) is False


def test_the_vacuum_status_is_read_under_both_names(mapping: Any) -> None:
    """Il catalogo scrive ``status``, il bridge storico ``state``: entrambi devono funzionare."""
    assert mapping.vacuum_status({"status": "cleaning"}) == "cleaning"
    assert mapping.vacuum_status({"state": "docked"}) == "docked"
    assert mapping.vacuum_status({}) is None
    assert mapping.activity_for(mapping.vacuum_status({"status": "cleaning"})) == "CLEANING"
