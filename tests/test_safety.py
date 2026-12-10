# ruff: noqa: PLR2004 — i valori sono fixture di protocollo, non numeri magici.
"""The gate between a consumer and a device.

A command is the one thing here that changes hardware. What matters is not that validation
*can* reject a bad value, but that a handler only ever sees what a rule has read: the canonical
copy is the contract, and an undeclared device must keep working exactly as before.
"""

from __future__ import annotations

import pytest

from core.safety import CommandDenied, SafetyGate, SafetyRule, check, get_safety_gate


def _rule(**overrides: object) -> SafetyRule:
    base: dict[str, object] = {"name": "target"}
    base.update(overrides)
    return SafetyRule(**base)  # type: ignore[arg-type]


def test_a_valid_payload_comes_back_as_a_canonical_copy() -> None:
    params = {"temperature": 40, "mode": "cool"}
    canonical = check(params, _rule(allowed_keys={"temperature", "mode"}))

    assert canonical == {"mode": "cool", "temperature": 40}
    assert list(canonical) == ["mode", "temperature"], "the copy has a stable key order"
    assert canonical is not params, "the caller must publish the copy, not its own input"


def test_keys_outside_the_allow_list_do_not_survive() -> None:
    canonical = check(
        {"temperature": 40, "unexpected": "smuggled"}, _rule(allowed_keys={"temperature"})
    )

    assert canonical == {"temperature": 40}


def test_without_an_allow_list_every_key_survives() -> None:
    assert check({"a": 1, "b": 2}, _rule()) == {"a": 1, "b": 2}


def test_a_missing_required_key_is_denied() -> None:
    with pytest.raises(CommandDenied) as excinfo:
        check({"mode": "cool"}, _rule(required_keys={"temperature"}))

    assert "temperature" in str(excinfo.value)
    assert excinfo.value.rule == "target"


def test_a_required_key_set_to_none_is_missing() -> None:
    with pytest.raises(CommandDenied):
        check({"temperature": None}, _rule(required_keys={"temperature"}))


@pytest.mark.parametrize("value", [15, 41, -3])
def test_a_value_outside_its_range_is_denied(value: int) -> None:
    with pytest.raises(CommandDenied, match="outside"):
        check({"temperature": value}, _rule(ranges={"temperature": (16, 40)}))


@pytest.mark.parametrize("value", [16, 40, 30.5])
def test_a_value_inside_its_range_passes(value: float) -> None:
    assert check({"temperature": value}, _rule(ranges={"temperature": (16, 40)})) == {
        "temperature": value
    }


def test_a_boolean_is_not_a_number() -> None:
    """``True`` is an ``int`` in Python; a bool where a temperature belongs is a bug."""
    with pytest.raises(CommandDenied, match="numeric"):
        check({"temperature": True}, _rule(ranges={"temperature": (0, 100)}))


def test_a_non_numeric_value_in_a_range_is_denied() -> None:
    with pytest.raises(CommandDenied, match="numeric"):
        check({"temperature": "40"}, _rule(ranges={"temperature": (16, 40)}))


def test_a_value_outside_its_choices_is_denied() -> None:
    with pytest.raises(CommandDenied, match="not in"):
        check({"mode": "turbo"}, _rule(choices={"mode": ["cool", "heat"]}))


def test_a_forbidden_key_is_denied_even_if_nothing_reads_it() -> None:
    with pytest.raises(CommandDenied, match="forbidden"):
        check({"temperature": 40, "factory_reset": True}, _rule(forbidden={"factory_reset"}))


def test_a_payload_nested_too_deeply_is_denied() -> None:
    deep: object = {"a": {"b": {"c": {"d": {"e": 1}}}}}
    with pytest.raises(CommandDenied, match="nested deeper"):
        check({"payload": deep}, _rule(max_depth=2))


def test_params_that_are_not_an_object_are_denied() -> None:
    with pytest.raises(CommandDenied, match="must be an object"):
        check(["not", "a", "dict"], _rule())  # type: ignore[arg-type]


def test_an_undeclared_device_passes_through_unchanged() -> None:
    gate = SafetyGate()

    assert gate.check("unknown-device", {"anything": 1}) == {"anything": 1}
    assert gate.get_rule("unknown-device") is None


def test_a_registered_device_is_validated() -> None:
    gate = SafetyGate()
    gate.register("device-1", _rule(ranges={"temperature": (16, 40)}))

    assert gate.check("device-1", {"temperature": 30}) == {"temperature": 30}
    with pytest.raises(CommandDenied):
        gate.check("device-1", {"temperature": 99})


def test_rules_are_per_device_and_can_be_removed() -> None:
    gate = SafetyGate()
    gate.register("device-1", _rule(required_keys={"temperature"}))
    gate.register("device-2", _rule())

    assert gate.list_devices() == ["device-1", "device-2"]
    with pytest.raises(CommandDenied):
        gate.check("device-1", {})
    assert gate.check("device-2", {}) == {}
    assert gate.unregister("device-1") is True
    assert gate.unregister("device-1") is False
    assert gate.check("device-1", {}) == {}


def test_the_process_wide_gate_is_a_singleton() -> None:
    assert get_safety_gate() is get_safety_gate()
