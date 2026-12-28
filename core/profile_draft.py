"""Draft a candidate device profile from observed JSON-over-MQTT traffic.

The draft is a proposal for a human to review: this module never writes a profile file,
never installs one and never onboards a device. Installation remains the explicit
``POST /api/ha/profiles`` step performed after review.

The deterministic builder reads the same wire shape the JSON-over-MQTT connector
understands: ``{"data": {"id": ..., "method": ..., "params": ...}}`` envelopes,
``properties_changed`` lists, flat property pushes, set calls and actions. It maps
observed property names onto the canonical state vocabulary with a conservative alias
table and leaves anything it cannot justify out of the draft, as a warning.

An optional LLM proposal may fill fields the rules could not infer. It is untrusted
input: only schema fields are accepted, every state mapping and handler must point at
observed evidence, and the merged candidate is validated before it is returned.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from adapters.base.models import DeviceCapability
from core.device_profile import DeviceProfile, is_installable_id
from core.entity_model import CANONICAL_STATE_KEYS

logger = logging.getLogger(__name__)

_CANONICAL = frozenset(CANONICAL_STATE_KEYS)
_PAIR_RE = re.compile(r"^\d+\.\d+$")
_SLUG_RE = re.compile(r"[^A-Za-z0-9]+")
_COMMAND_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,40}$")
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")

_ENVELOPE_KEYS = frozenset(
    {"data", "method", "params", "id", "result", "error", "code", "msg", "message"}
)
_IGNORED_FLAT_KEYS = _ENVELOPE_KEYS | {"properties_changed", "timestamp", "time"}
_STATE_LIST_KEYS = ("properties_changed", "properties", "state")
_SET_METHODS = frozenset({"set_properties", "set_prop", "set"})

_META_FIELDS = frozenset({"id", "name", "vendor", "model", "version", "firmware_range", "checks"})
_LLM_FIELDS = frozenset(
    {"name", "vendor", "model", "capabilities", "state_map", "commands", "cycles"}
)

_EXEMPT_COMMANDS = frozenset(
    {
        "turn_on",
        "turn_off",
        "power_on",
        "power_off",
        "off",
        "on",
        "start",
        "stop",
        "pause",
        "resume",
        "dock",
        "return_to_base",
        "locate",
        "play_sound",
        "clear_warning",
    }
)
_ACTION_COMMAND_ALIASES = {
    "charge": "dock",
    "return_home": "dock",
    "return_to_base": "dock",
    "resume": "start",
    "power_on": "turn_on",
    "power_off": "turn_off",
    "off": "turn_off",
}
_SET_COMMAND_FOR_KEY = {
    "mode": "set_mode",
    "fan_speed": "set_fan_speed",
    "temp_target": "set_temperature",
    "swing_mode": "set_swing",
    "position": "set_position",
    "brightness": "set_brightness",
    "speed": "set_speed",
}
_CAPABILITY_FOR_STATE: dict[str, DeviceCapability] = {
    "temp_target": DeviceCapability.TEMPERATURE_CONTROL,
    "mode": DeviceCapability.MODE_CONTROL,
    "fan_speed": DeviceCapability.FAN_SPEED_CONTROL,
    "swing_mode": DeviceCapability.SWING_CONTROL,
    "humidity": DeviceCapability.HUMIDITY_SENSOR,
    "temp_current": DeviceCapability.INDOOR_TEMP_SENSOR,
    "temp_outdoor": DeviceCapability.OUTDOOR_TEMP_SENSOR,
    "air_quality": DeviceCapability.AIR_QUALITY_SENSOR,
    "power_watts": DeviceCapability.POWER_MONITORING,
    "energy": DeviceCapability.ENERGY_REPORTING,
    "battery": DeviceCapability.BATTERY,
    "position": DeviceCapability.POSITION,
}
_NAME_ALIASES: dict[str, tuple[str, ...]] = {
    "power_watts": (
        "power_watts",
        "power_watt",
        "wattage",
        "watts",
        "active_power",
        "power_consumption",
        "power_usage",
    ),
    "energy": ("energy", "total_energy", "energy_kwh", "energy_consumed", "total_energy_kwh"),
    "temp_target": (
        "temp_target",
        "target_temperature",
        "target_temp",
        "temperature_target",
        "thermostat_target",
        "set_temperature",
    ),
    "temp_current": (
        "temp_current",
        "current_temperature",
        "current_temp",
        "indoor_temperature",
        "indoor_temp",
        "temp_actual",
        "ambient_temperature",
    ),
    "temp_outdoor": ("temp_outdoor", "outdoor_temperature", "outdoor_temp"),
    "humidity": ("humidity", "relative_humidity", "rh"),
    "mode": (
        "mode",
        "hvac_mode",
        "operation_mode",
        "cleaning_mode",
        "work_mode",
        "program",
    ),
    "fan_speed": (
        "fan_speed",
        "fan_mode",
        "fan_level",
        "wind_speed",
        "suction_level",
        "suction",
        "fan",
    ),
    "swing_mode": ("swing_mode", "swing", "swing_angle"),
    "battery": ("battery", "battery_level", "battery_percent", "battery_percentage"),
    "status": ("status", "activity", "run_state", "running_state", "job_status"),
    "position": ("position", "cover_position", "opening", "percent_open"),
    "brightness": ("brightness", "brightness_level", "light_level"),
    "speed": ("speed", "fan_speed_percent"),
    "air_quality": ("air_quality", "aqi", "air_quality_index"),
}
_ALIAS_TO_CANONICAL = {
    alias: canonical for canonical, aliases in _NAME_ALIASES.items() for alias in aliases
}
_CYCLE_TERMINAL = frozenset(
    {"done", "complete", "completed", "finished", "finish", "success", "succeeded"}
)
_SAFETY_FIELDS = frozenset(
    {
        "name",
        "allowed_keys",
        "required_keys",
        "ranges",
        "choices",
        "forbidden",
        "max_depth",
        "quiet_hours",
        "inhibit_key",
        "exempt",
    }
)


@dataclass
class _Vocabulary:
    """Wire identifiers to names, plus the enum table, parsed from an untrusted dict."""

    properties: dict[str, str] = field(default_factory=dict)
    actions: dict[str, str] = field(default_factory=dict)
    enums: dict[str, dict[str, str]] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Any) -> _Vocabulary:  # noqa: ANN401 - untrusted JSON
        if not isinstance(data, dict):
            return cls()
        raw_props = data.get("properties")
        raw_actions = data.get("actions")
        raw_enums = data.get("enums")
        return cls(
            properties={
                str(key): value
                for key, value in raw_props.items()
                if isinstance(value, str) and value.strip()
            }
            if isinstance(raw_props, dict)
            else {},
            actions={
                str(key): value
                for key, value in raw_actions.items()
                if isinstance(value, str) and value.strip()
            }
            if isinstance(raw_actions, dict)
            else {},
            enums={
                str(name): {str(k): str(v) for k, v in table.items()}
                for name, table in raw_enums.items()
                if isinstance(table, dict)
            }
            if isinstance(raw_enums, dict)
            else {},
        )

    def property_name(self, key: str) -> str | None:
        return self.properties.get(key)

    def action_name(self, key: str) -> str | None:
        return self.actions.get(key)

    def decode(self, name: str, value: Any) -> Any:  # noqa: ANN401 - wire value
        table = self.enums.get(name)
        if not table:
            return value
        return table.get(str(value), value)


@dataclass
class _PropertyObs:
    key: str
    name: str
    values: list[Any] = field(default_factory=list)


@dataclass
class _Observed:
    samples: int = 0
    properties: dict[str, _PropertyObs] = field(default_factory=dict)
    set_targets: dict[str, list[Any]] = field(default_factory=dict)
    actions: set[str] = field(default_factory=set)


def _text(value: Any) -> str:  # noqa: ANN401 - untrusted JSON
    return value.strip()[:200] if isinstance(value, str) else ""


def _as_int(value: Any) -> int | None:  # noqa: ANN401 - untrusted JSON
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _pair_key(siid: Any, piid: Any) -> str | None:  # noqa: ANN401 - untrusted JSON
    first = _as_int(siid)
    second = _as_int(piid)
    if first is None or second is None:
        return None
    return f"{first}.{second}"


def _normalize_name(name: str) -> str:
    split = _CAMEL_BOUNDARY.sub("_", name.strip())
    return _NON_ALNUM.sub("_", split.lower()).strip("_")


def _slug(text: str) -> str:
    cleaned = _SLUG_RE.sub("-", text.strip().lower()).strip("-._")[:64].strip("-._")
    if cleaned and is_installable_id(cleaned):
        return cleaned
    return "draft-device"


def _property_name(vocab: _Vocabulary, key: str) -> str:
    if _PAIR_RE.match(key):
        mapped = vocab.property_name(key)
        if mapped:
            return mapped
    return key


def _add_property(  # noqa: PLR0913
    vocab: _Vocabulary,
    observed: _Observed,
    key: str,
    *,
    value: Any = None,
    has_value: bool = False,
    from_set: bool = False,
) -> None:
    prop = observed.properties.get(key)
    if prop is None:
        prop = _PropertyObs(key=key, name=_property_name(vocab, key))
        observed.properties[key] = prop
    if from_set:
        observed.set_targets.setdefault(key, [])
        if has_value:
            observed.set_targets[key].append(value)
    elif has_value:
        prop.values.append(value)


def _observe_entries(
    entries: list[Any],
    *,
    method: str,
    vocab: _Vocabulary,
    observed: _Observed,
) -> bool:
    found = False
    is_set = method in _SET_METHODS
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        key = _pair_key(entry.get("siid"), entry.get("piid"))
        if key is None:
            continue
        found = True
        has_value = "value" in entry
        _add_property(
            vocab,
            observed,
            key,
            value=entry.get("value"),
            has_value=has_value,
            from_set=is_set and has_value,
        )
    return found


def _observe_flat(inner: dict[str, Any], vocab: _Vocabulary, observed: _Observed) -> None:
    for key, value in inner.items():
        if not isinstance(key, str) or key in _IGNORED_FLAT_KEYS:
            continue
        if value is None or isinstance(value, (dict, list)):
            continue
        wire_key = key.strip()
        if not wire_key:
            continue
        _add_property(vocab, observed, wire_key, value=value, has_value=True)


def _observe_payload(payload: Any, vocab: _Vocabulary, observed: _Observed) -> None:  # noqa: ANN401
    if not isinstance(payload, dict):
        return
    nested = payload.get("data")
    inner = nested if isinstance(nested, dict) else payload
    if not inner:
        return
    method = inner.get("method")
    method_text = method.strip().lower() if isinstance(method, str) else ""
    found = False
    params = inner.get("params")
    if isinstance(params, list):
        found = (
            _observe_entries(params, method=method_text, vocab=vocab, observed=observed) or found
        )
    elif isinstance(params, dict):
        action_key = _pair_key(params.get("siid"), params.get("aiid"))
        if action_key is not None:
            observed.actions.add(action_key)
            found = True
    result = inner.get("result")
    if isinstance(result, list):
        found = _observe_entries(result, method="", vocab=vocab, observed=observed) or found
    for list_key in _STATE_LIST_KEYS:
        entries = inner.get(list_key)
        if isinstance(entries, list):
            found = _observe_entries(entries, method="", vocab=vocab, observed=observed) or found
    if not found:
        _observe_flat(inner, vocab, observed)


def _as_payload(value: Any) -> Any:  # noqa: ANN401 - untrusted JSON
    if isinstance(value, str):
        text = value.strip()
        if text[:1] in {"{", "["}:
            try:
                return json.loads(text)
            except ValueError:
                return None
        return None
    return value


def _sample_payloads(sample: Any) -> list[Any]:  # noqa: ANN401 - untrusted JSON
    if not isinstance(sample, dict):
        return []
    if "request" in sample or "response" in sample:
        return [_as_payload(sample[key]) for key in ("request", "response") if key in sample]
    if "payload" in sample:
        return [_as_payload(sample["payload"])]
    return [sample]


def _observe_samples(samples: list[Any], vocab: _Vocabulary) -> _Observed:
    observed = _Observed()
    for sample in samples[:200]:
        observed.samples += 1
        for payload in _sample_payloads(sample):
            _observe_payload(payload, vocab, observed)
    return observed


def _resolve_canonical(  # noqa: PLR0911
    name: str, values: list[Any], *, settable: bool
) -> str | None:
    normalized = _normalize_name(name)
    if not normalized:
        return None
    if normalized == "power":
        if any(isinstance(value, bool) for value in values):
            return "power"
        numbers = [
            value
            for value in values
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        ]
        if numbers and any(value not in (0, 1) for value in numbers):
            return "power_watts"
        return "power"
    if normalized == "state":
        if any(isinstance(value, bool) for value in values):
            return "power"
        return "status"
    if normalized == "temperature":
        return "temp_target" if settable else "temp_current"
    if normalized in _CANONICAL:
        return normalized
    return _ALIAS_TO_CANONICAL.get(normalized)


def _build_state_map(
    observed: _Observed, warnings: list[str]
) -> tuple[dict[str, str], dict[str, str]]:
    state_map: dict[str, str] = {}
    canonical_by_key: dict[str, str] = {}
    for prop in observed.properties.values():
        settable = prop.key in observed.set_targets
        canonical = _resolve_canonical(prop.name, prop.values, settable=settable)
        if canonical is None:
            if _PAIR_RE.match(prop.key):
                warnings.append(
                    f"property {prop.key!r} is not in the mapping; "
                    "add it under mapping.properties to use it"
                )
            else:
                warnings.append(
                    f"property {prop.name!r} has no canonical state key; "
                    "add it to state_map by hand"
                )
            continue
        canonical_by_key[prop.key] = canonical
        if canonical in state_map:
            if state_map[canonical] != prop.name:
                warnings.append(
                    f"property {prop.name!r} also looks like {canonical!r} "
                    f"(already mapped from {state_map[canonical]!r}); kept the first"
                )
            continue
        state_map[canonical] = prop.name
    return state_map, canonical_by_key


def _safety_rule(  # noqa: PLR0913, PLR0917
    profile_id: str,
    command: str,
    wire_name: str,
    values: list[Any],
    vocab: _Vocabulary,
    warnings: list[str],
) -> dict[str, Any] | None:
    table = vocab.enums.get(wire_name)
    if table:
        choices = list(dict.fromkeys(table.values()))
        return {"name": f"{profile_id}-{command}", "choices": {"value": choices}}
    if not values:
        warnings.append(
            f"no safety rule drafted for {command!r}: no parameter values were observed"
        )
        return None
    decoded = [vocab.decode(wire_name, value) for value in values]
    unique = list(dict.fromkeys(decoded))
    numbers = [
        value for value in unique if isinstance(value, (int, float)) and not isinstance(value, bool)
    ]
    if len(numbers) == len(unique):
        low, high = min(numbers), max(numbers)
        warnings.append(
            f"safety range for {command!r} is the observed [{low}, {high}]; review the bounds"
        )
        return {"name": f"{profile_id}-{command}", "ranges": {"value": [low, high]}}
    if all(isinstance(value, str) for value in unique):
        warnings.append(
            f"safety choices for {command!r} are the observed values; review the full list"
        )
        return {"name": f"{profile_id}-{command}", "choices": {"value": unique}}
    warnings.append(f"no safety rule drafted for {command!r}: observed values are mixed types")
    return None


def _set_command(  # noqa: PLR0913, PLR0917
    profile_id: str,
    command: str,
    handler: str,
    wire_name: str,
    values: list[Any],
    vocab: _Vocabulary,
    warnings: list[str],
) -> dict[str, Any]:
    spec: dict[str, Any] = {"handler": handler, "deferrable": True}
    safety = _safety_rule(profile_id, command, wire_name, values, vocab, warnings)
    if safety is not None:
        spec["safety"] = safety
    return spec


def _action_commands(
    observed: _Observed,
    vocab: _Vocabulary,
    commands: dict[str, dict[str, Any]],
    warnings: list[str],
) -> None:
    def _action_sort(key: str) -> tuple[int, int]:
        first, second = key.split(".")
        return int(first), int(second)

    for key in sorted(observed.actions, key=_action_sort):
        action_name = vocab.action_name(key)
        if not action_name:
            warnings.append(
                f"action {key!r} is not in the mapping; "
                "add it under mapping.actions to turn it into a command"
            )
            continue
        normalized = _normalize_name(action_name)
        command = _ACTION_COMMAND_ALIASES.get(normalized, normalized)
        if not command or not _COMMAND_NAME_RE.match(command):
            warnings.append(f"action {action_name!r} cannot be used as a command name")
            continue
        if command in commands:
            continue
        if command.startswith("set_"):
            commands[command] = {"handler": action_name, "deferrable": True}
        else:
            commands[command] = {"handler": action_name, "exempt": True}


def _build_commands(
    profile_id: str,
    canonical_by_key: dict[str, str],
    observed: _Observed,
    vocab: _Vocabulary,
    warnings: list[str],
) -> dict[str, dict[str, Any]]:
    commands: dict[str, dict[str, Any]] = {}
    for key, values in observed.set_targets.items():
        canonical = canonical_by_key.get(key)
        prop = observed.properties.get(key)
        wire_name = prop.name if prop is not None else _property_name(vocab, key)
        if canonical is None:
            warnings.append(
                f"set target {key!r} ({wire_name!r}) has no canonical state key; command skipped"
            )
            continue
        handler = "set:" + key.replace(".", ":")
        if canonical == "power":
            commands.setdefault("turn_on", {"handler": handler, "exempt": True})
            commands.setdefault("turn_off", {"handler": handler, "exempt": True})
            warnings.append(
                f"turn_on and turn_off both target {handler!r}; verify polarity and payload"
            )
            continue
        command = _SET_COMMAND_FOR_KEY.get(canonical)
        if command is None:
            warnings.append(
                f"set target {wire_name!r} maps to {canonical!r}, which has no standard command"
            )
            continue
        if command not in commands:
            commands[command] = _set_command(
                profile_id, command, handler, wire_name, values, vocab, warnings
            )
    _action_commands(observed, vocab, commands, warnings)
    return commands


def _infer_capabilities(
    state_map: dict[str, str],
    commands: dict[str, dict[str, Any]],
    warnings: list[str],
) -> list[DeviceCapability]:
    capabilities: list[DeviceCapability] = []
    for canonical in state_map:
        capability = _CAPABILITY_FOR_STATE.get(canonical)
        if capability is not None and capability not in capabilities:
            capabilities.append(capability)
    if "brightness" in state_map and DeviceCapability.LIGHT_CONTROL not in capabilities:
        capabilities.append(DeviceCapability.LIGHT_CONTROL)
    if (
        any(command in commands for command in ("dock", "return_to_base", "locate"))
        and DeviceCapability.DOCK_CONTROL not in capabilities
    ):
        capabilities.append(DeviceCapability.DOCK_CONTROL)
    vacuum_like = {"start", "stop"} <= set(commands) and any(
        command in commands for command in ("pause", "dock", "return_to_base", "locate")
    )
    if vacuum_like and DeviceCapability.VACUUM not in capabilities:
        capabilities.append(DeviceCapability.VACUUM)
        warnings.append("added capability 'vacuum' from observed start/stop commands; review it")
    return capabilities


def _observe_llm_metadata(
    candidate: dict[str, Any], llm_fields: dict[str, Any], applied: list[str]
) -> None:
    for field_name in ("name", "vendor", "model"):
        if candidate.get(field_name):
            continue
        value = _text(llm_fields.get(field_name))
        if value:
            candidate[field_name] = value
            applied.append(field_name)


def _merge_llm_state_map(
    candidate: dict[str, Any],
    llm_state: Any,  # noqa: ANN401 - untrusted JSON
    observed: _Observed,
    warnings: list[str],
) -> bool:
    if llm_state is None:
        return False
    if not isinstance(llm_state, dict):
        warnings.append("LLM state_map proposal was not an object; ignored")
        return False
    observed_names = {prop.name for prop in observed.properties.values()}
    observed_names |= set(observed.properties)
    state_map: dict[str, str] = candidate["state_map"]
    applied = False
    for canonical, wire in llm_state.items():
        if not isinstance(canonical, str) or canonical not in _CANONICAL:
            warnings.append(f"LLM state_map key {canonical!r} is not canonical; ignored")
            continue
        wire_name = _text(wire)
        if not wire_name:
            warnings.append(f"LLM state_map entry for {canonical!r} has no wire name; ignored")
            continue
        if wire_name not in observed_names:
            warnings.append(
                f"LLM state_map entry {canonical!r} -> {wire_name!r} has no observed property; "
                "ignored"
            )
            continue
        if canonical in state_map:
            if state_map[canonical] != wire_name:
                warnings.append(
                    f"LLM state_map entry for {canonical!r} ignored: rules mapped it to "
                    f"{state_map[canonical]!r}"
                )
            continue
        if wire_name in state_map.values():
            warnings.append(
                f"LLM state_map entry for {canonical!r} ignored: wire name {wire_name!r} is "
                "already mapped"
            )
            continue
        state_map[canonical] = wire_name
        applied = True
    return applied


def _sanitize_safety(
    raw_safety: Any,  # noqa: ANN401 - untrusted JSON
    rule_name: str,
    command: str,
    warnings: list[str],
) -> dict[str, Any] | None:
    if not isinstance(raw_safety, dict):
        warnings.append(f"LLM safety rule for {command!r} was not an object; ignored")
        return None
    ignored = sorted(set(raw_safety) - _SAFETY_FIELDS)
    if ignored:
        warnings.append(f"LLM safety rule for {command!r} ignored fields {ignored}")
    clean = {key: raw_safety[key] for key in _SAFETY_FIELDS if key in raw_safety}
    if not _text(clean.get("name")):
        clean["name"] = rule_name
    return clean


def _observed_handlers(observed: _Observed, vocab: _Vocabulary) -> set[str]:
    handlers = {"set:" + key.replace(".", ":") for key in observed.set_targets}
    for action_key in observed.actions:
        action_name = vocab.action_name(action_key)
        if action_name:
            handlers.add(action_name)
    return handlers


def _merge_llm_commands(  # noqa: C901, PLR0913, PLR0917
    candidate: dict[str, Any],
    llm_commands: Any,  # noqa: ANN401 - untrusted JSON
    observed: _Observed,
    vocab: _Vocabulary,
    profile_id: str,
    warnings: list[str],
) -> bool:
    if llm_commands is None:
        return False
    if not isinstance(llm_commands, dict):
        warnings.append("LLM commands proposal was not an object; ignored")
        return False
    handlers = _observed_handlers(observed, vocab)
    commands: dict[str, dict[str, Any]] = candidate["commands"]
    applied = False
    for raw_name, raw_spec in llm_commands.items():
        if not isinstance(raw_name, str):
            warnings.append("LLM command name was not a string; ignored")
            continue
        name = raw_name.strip()
        if not _COMMAND_NAME_RE.match(name):
            warnings.append(f"LLM command name {raw_name!r} is not usable; ignored")
            continue
        if name in commands:
            continue
        if not isinstance(raw_spec, dict):
            warnings.append(f"LLM command {name!r} was not an object; ignored")
            continue
        handler = _text(raw_spec.get("handler"))
        if handler not in handlers:
            warnings.append(
                f"LLM command {name!r} ignored: handler {handler!r} has no observed evidence"
            )
            continue
        clean: dict[str, Any] = {"handler": handler}
        for flag in ("deferrable", "exempt"):
            if isinstance(raw_spec.get(flag), bool):
                clean[flag] = raw_spec[flag]
        if "safety" in raw_spec:
            safety = _sanitize_safety(raw_spec["safety"], f"{profile_id}-{name}", name, warnings)
            if safety is not None:
                clean["safety"] = safety
        commands[name] = clean
        applied = True
    return applied


def _merge_llm_fields(  # noqa: PLR0913, PLR0917
    candidate: dict[str, Any],
    llm_fields: dict[str, Any],
    observed: _Observed,
    vocab: _Vocabulary,
    profile_id: str,
    warnings: list[str],
) -> list[str]:
    ignored = sorted(set(llm_fields) - _LLM_FIELDS)
    if ignored:
        warnings.append(f"LLM fields ignored in a draft: {ignored}")
    applied: list[str] = []
    _observe_llm_metadata(candidate, llm_fields, applied)
    if _merge_llm_state_map(candidate, llm_fields.get("state_map"), observed, warnings):
        applied.append("state_map")
    if _merge_llm_commands(
        candidate, llm_fields.get("commands"), observed, vocab, profile_id, warnings
    ):
        applied.append("commands")
    return applied


def _merge_llm_capabilities(
    capabilities: list[DeviceCapability],
    llm_caps: Any,  # noqa: ANN401 - untrusted JSON
    warnings: list[str],
) -> bool:
    if llm_caps is None:
        return False
    if not isinstance(llm_caps, list):
        warnings.append("LLM capabilities proposal was not a list; ignored")
        return False
    applied = False
    allowed = {capability.value for capability in DeviceCapability}
    for raw in llm_caps:
        if not isinstance(raw, str):
            continue
        if raw not in allowed:
            warnings.append(f"LLM proposed unknown capability {raw!r}; ignored")
            continue
        capability = DeviceCapability(raw)
        if capability not in capabilities:
            capabilities.append(capability)
            applied = True
    return applied


def _resolve_cycles(
    state_map: dict[str, str],
    observed: _Observed,
    vocab: _Vocabulary,
    llm_cycles: Any,  # noqa: ANN401 - untrusted JSON
    warnings: list[str],
) -> tuple[dict[str, Any] | None, bool, bool]:
    if "mode" in state_map and "status" in state_map:
        status_name = state_map["status"]
        decoded = [
            vocab.decode(prop.name, value)
            for prop in observed.properties.values()
            if prop.name == status_name
            for value in prop.values
        ]
        terminal = any(
            isinstance(value, str) and value.strip().lower() in _CYCLE_TERMINAL for value in decoded
        )
        if terminal:
            warnings.append(
                "drafted 'cycles' because status reported a terminal outcome; review it"
            )
            return (
                {
                    "program_key": "mode",
                    "outcome_key": "status",
                    "energy_key": "energy" if "energy" in state_map else None,
                    "event_kind": "cycle_done",
                },
                True,
                False,
            )
    if llm_cycles is None:
        return None, False, False
    if not isinstance(llm_cycles, dict):
        warnings.append("LLM cycles proposal was not an object; ignored")
        return None, False, False
    program = llm_cycles.get("program_key", "mode")
    outcome = llm_cycles.get("outcome_key", "status")
    if (
        not isinstance(program, str)
        or not isinstance(outcome, str)
        or program not in state_map
        or outcome not in state_map
    ):
        warnings.append(
            "LLM cycles proposal ignored: program_key/outcome_key are not mapped state keys"
        )
        return None, False, False
    cycles = {"program_key": program, "outcome_key": outcome}
    energy_key = llm_cycles.get("energy_key")
    if energy_key is not None:
        if isinstance(energy_key, str) and energy_key in state_map:
            cycles["energy_key"] = energy_key
        else:
            warnings.append("LLM cycles energy_key is not a mapped state key; ignored")
    event_kind = llm_cycles.get("event_kind")
    if isinstance(event_kind, str) and event_kind.strip():
        cycles["event_kind"] = event_kind.strip()
    warnings.append("LLM proposed 'cycles'; review it")
    return cycles, False, True


def _draft_identity(meta: dict[str, Any], warnings: list[str]) -> tuple[str, str]:
    raw_id = _text(meta.get("id"))
    name = _text(meta.get("name"))
    if raw_id:
        if is_installable_id(raw_id):
            profile_id = raw_id
        else:
            profile_id = _slug(name or raw_id)
            warnings.append(
                f"meta.id {raw_id!r} is not installable as a file name; using {profile_id!r}"
            )
    else:
        profile_id = _slug(name)
    return profile_id, name


def _base_candidate(meta: dict[str, Any], warnings: list[str]) -> tuple[dict[str, Any], str]:
    profile_id, name = _draft_identity(meta, warnings)
    ignored = sorted(set(meta) - _META_FIELDS)
    if ignored:
        warnings.append(f"meta fields ignored when drafting: {ignored}")
    candidate: dict[str, Any] = {
        "id": profile_id,
        "version": _text(meta.get("version")) or "1.0.0",
        "name": name,
        "vendor": _text(meta.get("vendor")),
        "model": _text(meta.get("model")),
        "connector": "jsonmqtt",
        "protocol": "jsonmqtt-mqtt",
    }
    firmware_range = meta.get("firmware_range")
    if isinstance(firmware_range, dict):
        candidate["firmware_range"] = firmware_range
    elif firmware_range is not None:
        warnings.append("meta.firmware_range was not an object; ignored")
    checks = meta.get("checks")
    if isinstance(checks, list):
        candidate["checks"] = checks
    elif checks is not None:
        warnings.append("meta.checks was not a list; ignored")
    candidate["state_map"] = {}
    candidate["commands"] = {}
    return candidate, profile_id


def _error_item(error: Any) -> dict[str, str]:  # noqa: ANN401 - pydantic error dict
    location = error.get("loc", ())
    if not isinstance(location, (tuple, list)):
        location = (location,)
    return {
        "field": ".".join(str(part) for part in location),
        "message": str(error.get("msg", "invalid")),
        "type": str(error.get("type", "value_error")),
    }


def _validate_candidate(
    candidate: dict[str, Any],
) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
    try:
        profile = DeviceProfile.model_validate(candidate)
    except ValidationError as exc:
        return None, [
            _error_item(error) for error in exc.errors(include_url=False, include_input=False)
        ]
    return profile.to_dict(), []


def _has_evidence(candidate: dict[str, Any]) -> bool:
    if candidate.get("state_map") or candidate.get("commands"):
        return True
    generic = DeviceCapability.GENERIC.value
    return any(capability != generic for capability in candidate["capabilities"])


def _provenance_source(rules_fields: list[str], llm_fields: list[str]) -> str:
    if rules_fields and llm_fields:
        return "llm+rules"
    if llm_fields:
        return "llm"
    if rules_fields:
        return "rules"
    return "none"


def draft_profile(  # noqa: C901, PLR0912, PLR0915
    *,
    meta: dict[str, Any] | None = None,
    mapping: dict[str, Any] | None = None,
    samples: list[Any] | None = None,
    llm_fields: dict[str, Any] | None = None,
    llm_profile: str | None = None,
) -> dict[str, Any]:
    """Build a candidate profile from observed traffic, optionally blended with an LLM proposal.

    Returns ``{"draft", "valid", "errors", "warnings", "provenance", "installed": False}``.
    Nothing is written to disk and nothing is registered with the catalog.
    """
    meta_dict = meta if isinstance(meta, dict) else {}
    vocab = _Vocabulary.from_dict(mapping)
    observed = _observe_samples(list(samples) if isinstance(samples, list) else [], vocab)
    warnings: list[str] = []
    candidate, profile_id = _base_candidate(meta_dict, warnings)
    state_map, canonical_by_key = _build_state_map(observed, warnings)
    candidate["state_map"] = state_map
    commands = _build_commands(profile_id, canonical_by_key, observed, vocab, warnings)
    candidate["commands"] = commands

    llm_applied: list[str] = []
    llm_dict = llm_fields if isinstance(llm_fields, dict) else {}
    if llm_dict:
        llm_applied = _merge_llm_fields(candidate, llm_dict, observed, vocab, profile_id, warnings)

    capabilities = _infer_capabilities(candidate["state_map"], candidate["commands"], warnings)
    rules_fields: list[str] = []
    if candidate["state_map"]:
        rules_fields.append("state_map")
    if candidate["commands"]:
        rules_fields.append("commands")
    if capabilities:
        rules_fields.append("capabilities")

    if llm_dict and _merge_llm_capabilities(capabilities, llm_dict.get("capabilities"), warnings):
        llm_applied.append("capabilities")

    cycles, cycle_rules, cycle_llm = _resolve_cycles(
        candidate["state_map"], observed, vocab, llm_dict.get("cycles"), warnings
    )
    if cycles is not None:
        candidate["cycles"] = cycles
        if DeviceCapability.CYCLE_HISTORY not in capabilities:
            capabilities.append(DeviceCapability.CYCLE_HISTORY)
        if cycle_rules:
            rules_fields.append("cycles")
        if cycle_llm:
            llm_applied.append("cycles")
        if "capabilities" not in rules_fields and cycle_rules:
            rules_fields.append("capabilities")

    if not capabilities:
        capabilities.append(DeviceCapability.GENERIC)
        warnings.append(
            "no standard capability was inferred; the draft declares 'generic' and will expose "
            "raw state until you add capabilities"
        )
    candidate["capabilities"] = [capability.value for capability in capabilities]
    if not candidate["name"]:
        candidate["name"] = profile_id

    validated, errors = _validate_candidate(candidate)
    draft = validated if validated is not None else candidate
    if validated is not None and not _has_evidence(candidate):
        errors = [
            {
                "field": "state_map",
                "message": "no state, capability or command could be inferred from the supplied "
                "samples",
                "type": "missing_evidence",
            }
        ]
    valid = validated is not None and not errors
    rules_fields = sorted(set(rules_fields))
    llm_applied = sorted(set(llm_applied))
    provenance: dict[str, Any] = {
        "source": _provenance_source(rules_fields, llm_applied),
        "rules_fields": rules_fields,
        "llm_fields": llm_applied,
        "llm_profile": llm_profile if llm_applied else None,
        "samples": observed.samples,
        "properties": len(observed.properties),
        "actions": len(observed.actions),
        "installed": False,
    }
    warnings.append(
        "This is a draft proposal: review it before installing; nothing was written or installed."
    )
    return {
        "draft": draft,
        "valid": valid,
        "errors": errors,
        "warnings": warnings,
        "provenance": provenance,
        "installed": False,
    }
