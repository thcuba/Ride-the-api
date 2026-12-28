"""A device that describes itself, so the hub does not have to know it.

Until now a new device meant a new Python module: someone had to write the capabilities, the
state mapping, the safety rule and the command handler by hand, and every one of those was a
place to forget something. The result was that preflight, events, the gate and cycle history
were reachable only for the devices somebody had already written code for.

A profile is that knowledge as *data*. It says what the device is, which canonical state keys
it reports, which commands it accepts and under which rule, and which checks prove it is
reachable. Everything else — the catalog entry, the safety rule, the cycle store, the preflight
group — is derived from it. A device that does not exist yet can be declared today.

Two deliberate choices:

* ``extra="forbid"``. A typo in a profile is a validation error, not a field that silently
  does nothing. The failure mode of a permissive schema is a device that looks configured and
  is not.
* a state key outside ``CANONICAL_STATE_KEYS`` is refused. The canonical vocabulary is the
  contract every consumer reads; a profile that invents ``temperature`` instead of
  ``temp_target`` would produce an entity nobody can see.

A profile that fails validation never stops the server: it is reported by the preflight as a
``fail`` with the schema error, because a broken profile for one device must not take the
others down.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from adapters.base.models import DeviceCapability
from core.entity_model import CANONICAL_STATE_KEYS
from core.safety import DEFAULT_EXEMPT, SafetyRule, parse_window

logger = logging.getLogger(__name__)

# Where profiles live when nobody says otherwise. Data, not code: adding a device is adding a
# file, and the file can be shipped by a third party without touching this repository.
DEFAULT_PROFILES_DIR = "core/device_profiles"

_CANONICAL = frozenset(CANONICAL_STATE_KEYS)
_NUMERIC_VERSION_RE = re.compile(r"^\d+(?:\.\d+){0,5}$")


def _numeric_version(value: str) -> tuple[int, ...]:
    """A dotted numeric version as a comparable tuple, trailing zeros trimmed.

    ``1.0`` and ``1.0.0`` compare equal; ``1.10`` is newer than ``1.9`` (string order would say
    the opposite). Anything that is not dotted digits is refused rather than guessed at.
    """
    text = value.strip()
    if not _NUMERIC_VERSION_RE.match(text):
        raise ValueError(f"{value!r} is not a dotted numeric version (e.g. '1.0.0')")
    parts = [int(part) for part in text.split(".")]
    while len(parts) < 6:  # noqa: PLR2004 - pad to the maximum accepted segment count
        parts.append(0)
    return tuple(parts)


class FirmwareRange(BaseModel):
    """The firmware versions a profile is known to work with, inclusive bounds.

    Both bounds are optional, but at least one must be present: a range that constrains nothing
    is a claim nobody can check. The comparison is numeric per segment, so ``1.10`` is newer than
    ``1.9``.

    This is metadata for install/review: nothing refuses to load a profile because a device
    reports an out-of-range firmware, because saying so is the review's job, not the loader's.
    """

    model_config = ConfigDict(extra="forbid")

    min: str = ""
    max: str = ""

    @field_validator("min", "max")
    @classmethod
    def _valid_bound(cls, value: str) -> str:
        text = value.strip()
        if not text:
            return ""
        _numeric_version(text)
        return text

    @model_validator(mode="after")
    def _ordered(self) -> FirmwareRange:
        if not self.min and not self.max:
            raise ValueError("a firmware_range needs at least one of 'min' or 'max'")
        if self.min and self.max and _numeric_version(self.min) > _numeric_version(self.max):
            raise ValueError(f"firmware_range.min {self.min!r} is newer than max {self.max!r}")
        return self

    def contains(self, firmware: str) -> bool:
        """True when ``firmware`` falls inside the declared bounds.

        A firmware string that is not a dotted numeric version cannot be placed in the range,
        so it is reported as not matching instead of raising: the caller is asking a question
        about a device, not validating a profile.
        """
        try:
            key = _numeric_version(firmware)
        except ValueError:
            return False
        if self.min and key < _numeric_version(self.min):
            return False
        return not (self.max and key > _numeric_version(self.max))


class CommandSpec(BaseModel):
    """One command a device accepts, and the rule that decides whether it may run.

    ``handler`` is the name the connector's transport knows; a profile never contains code.
    ``safety`` is the declarative rule (``core/safety.py``) applied before the handler sees
    anything. ``deferrable`` says the command may be scheduled for later, and ``exempt`` lists
    the commands that are never held by quiet hours or an inhibit flag.
    """

    model_config = ConfigDict(extra="forbid")

    handler: str = ""
    safety: SafetyRule | None = None
    deferrable: bool = False
    exempt: bool = False


class CycleSpec(BaseModel):
    """Which state fields describe a work cycle, for the cycle history (``core/cycle_history``).

    A device that runs a job with a beginning and an end — a robot that cleans, a washer that
    washes — says here which field carries the program, which the outcome, and which the energy.
    Nothing is inferred from the field names.
    """

    model_config = ConfigDict(extra="forbid")

    program_key: str = "mode"
    outcome_key: str = "status"
    energy_key: str | None = "energy"
    event_kind: str = "cycle_done"

    @field_validator("program_key", "outcome_key", "energy_key")
    @classmethod
    def _canonical(cls, value: str | None) -> str | None:
        if value is not None and value not in _CANONICAL:
            raise ValueError(
                f"{value!r} is not a canonical state key; use one of {sorted(_CANONICAL)}"
            )
        return value


class CheckSpec(BaseModel):
    """A check this device adds to the preflight.

    ``kind`` is one of the neutral checks the preflight knows (``tcp``, ``http``, ``cert``);
    ``target`` is what it is applied to (``host:port``, a URL, a hostname). A profile cannot
    introduce a new kind of check, because a check nobody implements is a check that always
    passes.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    kind: str = "tcp"
    target: str = ""
    message: str = ""

    @field_validator("kind")
    @classmethod
    def _known_kind(cls, value: str) -> str:
        allowed = {"tcp", "http", "cert"}
        if value not in allowed:
            raise ValueError(f"unknown check kind {value!r}; use one of {sorted(allowed)}")
        return value


class DeviceProfile(BaseModel):
    """Everything the hub needs to know about one device, declared instead of coded."""

    model_config = ConfigDict(extra="forbid")

    id: str
    version: str
    firmware_range: FirmwareRange | None = None
    name: str = ""
    vendor: str = ""
    model: str = ""
    connector: str = ""
    protocol: str = ""
    capabilities: list[DeviceCapability] = Field(default_factory=list)
    state_map: dict[str, str] = Field(default_factory=dict)
    commands: dict[str, CommandSpec] = Field(default_factory=dict)
    cycles: CycleSpec | None = None
    checks: list[CheckSpec] = Field(default_factory=list)
    entities: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def _identifier(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("a profile needs an id")
        if any(ch.isspace() for ch in text):
            raise ValueError(f"profile id {value!r} must not contain whitespace")
        return text

    @field_validator("version")
    @classmethod
    def _version(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("a profile needs a version")
        if any(ch.isspace() for ch in text):
            raise ValueError(f"profile version {value!r} must not contain whitespace")
        return text

    @field_validator("state_map")
    @classmethod
    def _canonical_state_map(cls, value: dict[str, str]) -> dict[str, str]:
        unknown = sorted(set(value) - _CANONICAL)
        if unknown:
            raise ValueError(
                f"state_map keys {unknown} are not canonical; use one of {sorted(_CANONICAL)}"
            )
        return value

    @model_validator(mode="after")
    def _consistent(self) -> DeviceProfile:
        """A profile that contradicts itself is refused here, not discovered at 22:00."""
        if self.cycles is not None and DeviceCapability.CYCLE_HISTORY not in self.capabilities:
            raise ValueError(
                "a profile with 'cycles' must declare the 'cycle_history' capability, "
                "otherwise no consumer will ask for the history"
            )
        for name, spec in self.commands.items():
            if spec.safety is not None and spec.safety.quiet_hours is not None:
                # Parsed here so a malformed window is a profile error, not a command that
                # silently never runs.
                parse_window(spec.safety.quiet_hours)
            if spec.exempt and spec.safety is not None:
                spec.safety.exempt = set(spec.safety.exempt) | {name}
        return self

    # ── derived views ────────────────────────────────────────────────────────────────────

    def safety_rules(self) -> dict[str, SafetyRule]:
        """The rule each command is judged by, keyed by command name.

        A command with no declared rule gets a permissive one that still carries the device's
        quiet hours and inhibit key: the *when* is a property of the device, the *what* is a
        property of the command.
        """
        rules: dict[str, SafetyRule] = {}
        for name, spec in self.commands.items():
            rule = spec.safety
            if rule is None:
                rule = SafetyRule(name=f"{self.id}:{name}", exempt=set(DEFAULT_EXEMPT))
            rules[name] = rule
        return rules

    def combined_rule(self) -> SafetyRule | None:
        """One rule for the whole device, for the catalog's single-rule-per-device gate.

        The catalog applies one rule per device, so the profile's per-command rules are merged
        into the union of what they allow. A command that declares nothing contributes nothing,
        which is the same as today's behaviour for an undeclared device.
        """
        rules = [rule for rule in self.safety_rules().values() if rule is not None]
        if not rules:
            return None
        allowed: set[str] | None = set()
        required: set[str] = set()
        ranges: dict[str, tuple[float, float]] = {}
        choices: dict[str, Any] = {}
        forbidden: set[str] = set()
        exempt: set[str] = set()
        quiet_hours: str | None = None
        inhibit_key: str | None = None
        for rule in rules:
            if rule.allowed_keys is None:
                allowed = None
            elif allowed is not None:
                allowed |= set(rule.allowed_keys)
            required |= set(rule.required_keys)
            ranges.update(rule.ranges)
            choices.update(rule.choices)
            forbidden |= set(rule.forbidden)
            exempt |= set(rule.exempt)
            quiet_hours = quiet_hours or rule.quiet_hours
            inhibit_key = inhibit_key or rule.inhibit_key
        return SafetyRule(
            name=f"{self.id}:profile",
            allowed_keys=allowed,
            required_keys=required,
            ranges=ranges,
            choices=choices,
            forbidden=forbidden,
            quiet_hours=quiet_hours,
            inhibit_key=inhibit_key,
            exempt=exempt,
        )

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class ProfileError(Exception):
    """A profile file that could not be read or validated. Never fatal."""

    def __init__(self, source: str, reason: str) -> None:
        self.source = source
        self.reason = reason
        super().__init__(f"{source}: {reason}")


def load_profile(path: Path) -> DeviceProfile:
    """Read and validate one profile file. Raises ``ProfileError`` with a readable reason."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - a broken file is reported, not raised further
        raise ProfileError(path.name, f"unreadable: {exc}") from exc
    if not isinstance(raw, dict):
        raise ProfileError(path.name, "a profile must be a JSON object")
    try:
        return DeviceProfile.model_validate(raw)
    except Exception as exc:  # noqa: BLE001 - pydantic's message is the useful part
        raise ProfileError(path.name, str(exc)) from exc


def profiles_dir() -> Path:
    """The directory shipped profiles are read from, resolved for source and frozen layouts."""
    from core.paths import resource_path  # noqa: PLC0415 - only needed when loading

    return resource_path(DEFAULT_PROFILES_DIR)


def installed_profiles_dir() -> Path:
    """The writable directory reviewed profiles are installed into.

    It lives next to the device databases (``<device_db_dir>/../profiles``), not inside the
    frozen bundle: the shipped ``core/device_profiles`` directory is read-only once packaged,
    and user-installed data must never be written next to executable resources.
    """
    from core.config import get_config  # noqa: PLC0415 - lazy, and optional in tests

    try:
        config = get_config()
        base = getattr(getattr(config, "core", None), "device_db_dir", None) or "./ridebase/devices"
    except Exception:  # noqa: BLE001 - no config file is a valid deployment; use the default
        base = "./ridebase/devices"
    return Path(base).parent / "profiles"


def _read_dir(base: Path) -> tuple[list[DeviceProfile], list[ProfileError]]:
    """Every readable profile in one directory, first id wins, broken files collected."""
    profiles: list[DeviceProfile] = []
    errors: list[ProfileError] = []
    if not base.is_dir():
        return profiles, errors
    seen: set[str] = set()
    for path in sorted(base.glob("*.json")):
        try:
            profile = load_profile(path)
        except ProfileError as exc:
            logger.warning("Device profile %s ignored: %s", exc.source, exc.reason)
            errors.append(exc)
            continue
        if profile.id in seen:
            error = ProfileError(path.name, f"duplicate profile id {profile.id!r}")
            logger.warning("Device profile %s ignored: %s", error.source, error.reason)
            errors.append(error)
            continue
        seen.add(profile.id)
        profiles.append(profile)
    return profiles, errors


def _merge(shipped: list[DeviceProfile], installed: list[DeviceProfile]) -> list[DeviceProfile]:
    """Installed profiles replace a shipped one with the same id, wherever it sits."""
    merged = list(shipped)
    index = {profile.id: position for position, profile in enumerate(merged)}
    for profile in installed:
        if profile.id in index:
            merged[index[profile.id]] = profile
        else:
            index[profile.id] = len(merged)
            merged.append(profile)
    return merged


def load_profiles(directory: Path | None = None) -> tuple[list[DeviceProfile], list[ProfileError]]:
    """Every valid profile, plus the errors of the ones that are not.

    With ``directory`` only that directory is read. Without it, the shipped profiles are read
    first and the installed ones second; an installed profile replaces a shipped one with the
    same id, because installing a newer reviewed version is the whole point of the directory.

    A missing directory is not an error: a deployment with no profiles is the default, and it
    must behave exactly as it did before profiles existed.
    """
    if directory is not None:
        return _read_dir(directory)
    shipped, shipped_errors = _read_dir(profiles_dir())
    installed, installed_errors = _read_dir(installed_profiles_dir())
    return _merge(shipped, installed), shipped_errors + installed_errors


_INSTALLABLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def is_installable_id(profile_id: str) -> bool:
    """True when ``profile_id`` is safe to use as a file name inside the installed directory."""
    return bool(_INSTALLABLE_ID_RE.match(profile_id)) and ".." not in profile_id


def install_profile(profile: DeviceProfile, directory: Path | None = None) -> dict[str, Any]:
    """Write an already validated, explicitly reviewed profile to the installed directory.

    Nothing is downloaded here: the caller passes the exact profile it reviewed. The file is
    written atomically under ``<id>.json`` and replaces any earlier installed file for that id.
    Raises ``ValueError`` for an id that cannot be a file name and ``OSError`` if the write
    fails.
    """
    if not is_installable_id(profile.id):
        raise ValueError(f"profile id {profile.id!r} is not installable as a file name")
    target_dir = directory if directory is not None else installed_profiles_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / f"{profile.id}.json"
    previous_version: str | None = None
    if path.is_file():
        try:
            previous_version = load_profile(path).version
        except ProfileError:
            previous_version = None
    shipped_ids = {item.id for item in _read_dir(profiles_dir())[0]}
    payload = json.dumps(profile.to_dict(), indent=2, ensure_ascii=False) + "\n"
    tmp = target_dir / f".{profile.id}.json.tmp"
    try:
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(path)
    finally:
        if tmp.exists():
            with contextlib.suppress(OSError):
                tmp.unlink()
    return {
        "id": profile.id,
        "version": profile.version,
        "path": str(path),
        "replaced": previous_version is not None,
        "previous_version": previous_version,
        "overrides_shipped": profile.id in shipped_ids,
    }
