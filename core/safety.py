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

A rule can also say *when* a command may run: ``quiet_hours`` is a window in which the
device must not be disturbed, and ``inhibit_key`` names a state field that, when true,
holds everything back. Both are judged against the moment the command is actually
executed, not the moment it was requested — a command deferred to 07:00 is judged at
07:00. Commands listed in ``exempt`` (stop, pause, off) are never held: a device that
cannot be stopped is worse than a device that runs an hour late.

Adapted from the guard in ``JustAnotherPU/mova-local-ha`` (``mova_local/guard.py``,
rules R1-R4) and the start gate in ``JustAnotherPU/hisense-local-ha``
(``hisense_local/gate.py``), reduced to the vendor-neutral mechanism. See
THIRD_PARTY_NOTICES.md.

Original work: Copyright (c) JustAnotherPU -- MIT License.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence  # noqa: TC003 - pydantic resolves it for CommandSpec
from dataclasses import dataclass, field
from datetime import datetime, time
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import Field

if TYPE_CHECKING:
    from collections.abc import Mapping

logger = logging.getLogger(__name__)

# A payload nested deeper than this is not a command we understand. The limit exists
# because a deeply nested body is a way to make a device allocate more than it should.
DEFAULT_MAX_DEPTH = 4

# Commands that must never be held back by a time window or an inhibit flag. A device
# that cannot be stopped is a safety problem, not a scheduling preference.
DEFAULT_EXEMPT: frozenset[str] = frozenset(
    {"stop", "pause", "off", "turn_off", "power_off", "dock", "return_to_base"}
)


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
    ``quiet_hours`` -- ``"HH:MM-HH:MM"`` window in which the device must not be
    disturbed; a window whose end is before its start wraps past midnight.
    ``inhibit_key`` -- a state field that, when truthy, holds every non-exempt command.
    ``exempt`` -- commands never held by ``quiet_hours`` or ``inhibit_key``.
    ``commands`` -- derived per-command rules of a device-wide rule; parameter checks are
    dispatched to the entry named by the command being validated.
    """

    name: str
    allowed_keys: set[str] | None = None
    required_keys: set[str] = field(default_factory=set)
    ranges: dict[str, tuple[float, float]] = field(default_factory=dict)
    choices: dict[str, Sequence[Any]] = field(default_factory=dict)
    forbidden: set[str] = field(default_factory=set)
    max_depth: int = DEFAULT_MAX_DEPTH
    quiet_hours: str | None = None
    inhibit_key: str | None = None
    exempt: set[str] = field(default_factory=lambda: set(DEFAULT_EXEMPT))
    commands: Annotated[dict[str, SafetyRule], Field(exclude=True)] = field(default_factory=dict)

    def is_exempt(self, command: str | None) -> bool:
        """True when ``command`` may run even inside a quiet window or an inhibit."""
        return command is not None and command in self.exempt


def parse_window(spec: str) -> tuple[time, time]:
    """Parse ``"HH:MM-HH:MM"`` into a ``(start, end)`` pair.

    Raises ``ValueError`` for anything else: a window nobody can read is a window
    that would silently never apply, which is worse than a startup error.
    """
    text = spec.strip()
    if text.count("-") != 1:
        raise ValueError(f"quiet_hours must be 'HH:MM-HH:MM', got {spec!r}")
    start_text, end_text = text.split("-")
    try:
        start = time.fromisoformat(start_text.strip())
        end = time.fromisoformat(end_text.strip())
    except ValueError as exc:
        raise ValueError(f"quiet_hours must be 'HH:MM-HH:MM', got {spec!r}") from exc
    return start, end


def in_window(moment: time, start: time, end: time) -> bool:
    """True when ``moment`` falls inside ``[start, end)``, wrapping past midnight.

    ``22:00-07:00`` covers 23:30 and 06:00 but not 12:00. A window whose start
    equals its end is empty, not all day: "no quiet hours" must be expressible.
    """
    if start == end:
        return False
    if start < end:
        return start <= moment < end
    return moment >= start or moment < end


def _check_window(rule: SafetyRule, command: str | None, now: datetime | None) -> None:
    if rule.quiet_hours is None or rule.is_exempt(command):
        return
    start, end = parse_window(rule.quiet_hours)
    moment = (now or datetime.now()).time()
    if in_window(moment, start, end):
        raise CommandDenied(
            rule.name,
            f"{command or 'command'} is held during quiet hours {rule.quiet_hours}",
        )


def _check_inhibit(rule: SafetyRule, command: str | None, state: Mapping[str, Any] | None) -> None:
    if rule.inhibit_key is None or rule.is_exempt(command) or state is None:
        return
    if state.get(rule.inhibit_key):
        raise CommandDenied(
            rule.name,
            f"{command or 'command'} is inhibited by {rule.inhibit_key!r}",
        )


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
    params: dict[str, Any],
    rule: SafetyRule,
    *,
    command: str | None = None,
    now: datetime | None = None,
    state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate ``params`` against ``rule`` and return the canonical copy.

    Raises ``CommandDenied`` on any violation. The caller must send the returned
    dict, never its own input.

    ``now`` and ``state`` are what the time window and the inhibit flag are judged
    against. A caller that defers a command passes the moment it will run, so the
    decision is made then and not when the request arrived.
    """
    if not isinstance(params, dict):
        raise CommandDenied(rule.name, "params must be an object")

    effective = rule.commands.get(command, rule) if command is not None else rule
    if _depth(params) > effective.max_depth:
        raise CommandDenied(effective.name, f"payload nested deeper than {effective.max_depth}")

    _check_forbidden(params, effective)
    _check_required(params, effective)
    _check_ranges(params, effective)
    _check_choices(params, effective)
    _check_window(rule, command, now)
    _check_inhibit(rule, command, state)

    canonical = _canonical(params, effective)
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
        self,
        device_id: str,
        params: dict[str, Any],
        *,
        command: str | None = None,
        now: datetime | None = None,
        state: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Validate against the device's rule, or pass through when none is declared."""
        rule = self._rules.get(device_id)
        if rule is None:
            return dict(params)
        return check(params, rule, command=command, now=now, state=state)


_safety_gate: SafetyGate | None = None


def get_safety_gate() -> SafetyGate:
    """The process-wide gate. Rules are registered by whoever knows the hardware."""
    global _safety_gate  # noqa: PLW0603 - a single lazily built process-wide gate
    if _safety_gate is None:
        _safety_gate = SafetyGate()
    return _safety_gate
