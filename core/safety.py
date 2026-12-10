"""Declarative gate for outbound device commands.

A command that reaches a device has already been through several layers that each
trust the one before it: a consumer (Home Assistant, a webhook) built the value, the
catalog routed it, and the connector's handler put it on the wire. None of those
layers is the right place to decide whether a value is *legal* — the consumer does
not know the hardware, and the handler is already committed to sending.

This module is that decision, made once and declaratively. A rule says which keys
may survive, which are required, what range a number may fall in, and which keys
must never be sent. ``check`` returns a *canonical copy*: only keys a rule has read
reach the device, so a handler cannot accidentally forward something nobody
validated.

The rules themselves live nowhere in this module. They are declared per device
where the hardware facts are known, because a valid target temperature is a fact
about a model, not about this software.

Adapted from the guard in ``JustAnotherPU/mova-local-ha`` (``mova_local/guard.py``,
rules R1-R4), reduced to the vendor-neutral mechanism. See THIRD_PARTY_NOTICES.md.

Original work: Copyright (c) JustAnotherPU -- MIT License.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

logger = logging.getLogger(__name__)

# A payload nested deeper than this is not a command we understand. The limit exists
# because a deeply nested body is a way to make a device allocate more than it should.
DEFAULT_MAX_DEPTH = 4


class CommandDenied(Exception):
    """A command failed validation and must not reach the device."""

    def __init__(self, rule: str, reason: str) -> None:
        self.rule = rule
        self.reason = reason
        super().__init__(f"[{rule}] {reason}")


@dataclass
class SafetyRule:
    """One declarative constraint on a command's parameters.

    ``allowed_keys`` -- if set, only these keys survive into the canonical copy.
    ``required_keys`` -- must be present and not ``None``.
    ``ranges`` -- ``{key: (low, high)}``, inclusive, numeric only.
    ``choices`` -- ``{key: allowed values}``.
    ``forbidden`` -- keys that must never be sent.
    ``max_depth`` -- reject payloads nested deeper than this.
    """

    name: str
    allowed_keys: set[str] | None = None
    required_keys: set[str] = field(default_factory=set)
    ranges: dict[str, tuple[float, float]] = field(default_factory=dict)
    choices: dict[str, Iterable[Any]] = field(default_factory=dict)
    forbidden: set[str] = field(default_factory=set)
    max_depth: int = DEFAULT_MAX_DEPTH


def _depth(value: Any, current: int = 0) -> int:  # noqa: ANN401 - any JSON value
    if isinstance(value, dict):
        return max((_depth(item, current + 1) for item in value.values()), default=current)
    if isinstance(value, list | tuple):
        return max((_depth(item, current + 1) for item in value), default=current)
    return current


def _canonical(params: dict[str, Any], rule: SafetyRule) -> dict[str, Any]:
    """Only declared keys, in a stable order — so the copy is reproducible."""
    keys = rule.allowed_keys if rule.allowed_keys is not None else set(params)
    return {key: params[key] for key in sorted(keys) if key in params}


def _check_forbidden(params: dict[str, Any], rule: SafetyRule) -> None:
    for key in rule.forbidden:
        if key in params:
            raise CommandDenied(rule.name, f"key {key!r} is forbidden")


def _check_required(params: dict[str, Any], rule: SafetyRule) -> None:
    for key in rule.required_keys:
        if params.get(key) is None:
            raise CommandDenied(rule.name, f"missing required key {key!r}")


def _check_ranges(params: dict[str, Any], rule: SafetyRule) -> None:
    for key, (low, high) in rule.ranges.items():
        if params.get(key) is None:
            continue
        value = params[key]
        # ``True`` is an ``int`` in Python; a bool where a number belongs is a bug, not a 1.
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise CommandDenied(rule.name, f"{key!r} must be numeric")
        if not low <= value <= high:
            raise CommandDenied(rule.name, f"{key!r}={value} outside [{low}, {high}]")


def _check_choices(params: dict[str, Any], rule: SafetyRule) -> None:
    for key, allowed in rule.choices.items():
        if params.get(key) is None:
            continue
        allowed_set = set(allowed)
        if params[key] not in allowed_set:
            raise CommandDenied(
                rule.name,
                f"{key!r}={params[key]!r} not in {sorted(map(str, allowed_set))}",
            )


def check(
    params: dict[str, Any], rule: SafetyRule, *, command: str | None = None
) -> dict[str, Any]:
    """Validate ``params`` against ``rule`` and return the canonical copy.

    Raises ``CommandDenied`` on any violation. The caller must send the returned
    dict, never its own input.
    """
    if not isinstance(params, dict):
        raise CommandDenied(rule.name, "params must be an object")

    if _depth(params) > rule.max_depth:
        raise CommandDenied(rule.name, f"payload nested deeper than {rule.max_depth}")

    _check_forbidden(params, rule)
    _check_required(params, rule)
    _check_ranges(params, rule)
    _check_choices(params, rule)

    canonical = _canonical(params, rule)
    logger.debug("safety: rule=%s command=%s keys=%s", rule.name, command, sorted(canonical))
    return canonical


class SafetyGate:
    """Holds the per-device rules and applies them to outbound commands.

    A device with no declared rule passes through: this gate adds constraints, it
    does not invent them, and a rule nobody wrote must not silently block hardware
    that was working before.
    """

    def __init__(self, rules: dict[str, SafetyRule] | None = None) -> None:
        self._rules: dict[str, SafetyRule] = dict(rules or {})

    def register(self, device_id: str, rule: SafetyRule) -> None:
        self._rules[device_id] = rule

    def get_rule(self, device_id: str) -> SafetyRule | None:
        return self._rules.get(device_id)

    def unregister(self, device_id: str) -> bool:
        return self._rules.pop(device_id, None) is not None

    def list_devices(self) -> list[str]:
        return sorted(self._rules)

    def check(
        self, device_id: str, params: dict[str, Any], *, command: str | None = None
    ) -> dict[str, Any]:
        """Validate against the device's rule, or pass through when none is declared."""
        rule = self._rules.get(device_id)
        if rule is None:
            return dict(params)
        return check(params, rule, command=command)


_safety_gate: SafetyGate | None = None


def get_safety_gate() -> SafetyGate:
    """The process-wide gate. Rules are registered by whoever knows the hardware."""
    global _safety_gate  # noqa: PLW0603 - a single lazily built process-wide gate
    if _safety_gate is None:
        _safety_gate = SafetyGate()
    return _safety_gate
