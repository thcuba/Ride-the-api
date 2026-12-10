"""Wire format of JSON-over-MQTT device protocols: topics and message envelopes.

Two things differ between device families and neither belongs inside the adapter: how the
topic is laid out, and how the JSON envelope wraps a call. Both are described here as data.

A topic schema is a pattern with ``{placeholders}``::

    /{channel}/{device_id}/{uid}/{model}/{region}/

Matching is by segment, placeholders take one segment each, and every other segment must
match literally. A device that adds a trailing slash, a leading slash or three extra segments
still parses as long as the pattern says where the values are — devices are not consistent
about this and the schema must be able to absorb it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

PLACEHOLDER = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


@dataclass(frozen=True)
class TopicSchema:
    """A topic pattern with named placeholders, parsed and formatted both ways."""

    pattern: str

    def parse(self, topic: str | None) -> dict[str, str] | None:
        """Return the placeholder values, or None when the topic does not fit the pattern."""
        if not topic:
            return None
        pattern_parts = self._parts(self.pattern)
        topic_parts = self._parts(topic)
        if len(pattern_parts) != len(topic_parts):
            return None
        values: dict[str, str] = {}
        for wanted, found in zip(pattern_parts, topic_parts, strict=True):
            match = PLACEHOLDER.fullmatch(wanted)
            if match:
                if not found:
                    return None
                values[match.group(1)] = found
            elif wanted != found:
                return None
        return values

    def format(self, **values: Any) -> str:
        """Render the pattern, leaving unknown placeholders untouched.

        Leading and trailing slashes are preserved: in MQTT they are part of the topic, and
        ``/result/<did>/`` is not the same topic as ``result/<did>``.
        """
        segments: list[str] = []
        for part in self._parts(self.pattern):
            match = PLACEHOLDER.fullmatch(part)
            segments.append(str(values.get(match.group(1), part)) if match else part)
        rendered = "/".join(segments)
        if self.pattern.startswith("/"):
            rendered = "/" + rendered
        if self.pattern.endswith("/") and not rendered.endswith("/"):
            rendered += "/"
        return rendered

    @staticmethod
    def _parts(topic: str) -> list[str]:
        """Split a topic into segments, ignoring leading/trailing/borderline duplicates."""
        stripped = topic.strip("/")
        return [part for part in stripped.split("/") if part] if stripped else []


@dataclass(frozen=True)
class Envelope:
    """Where the call lives inside the JSON payload.

    ``data_key`` names the wrapper (``None`` for a flat payload). ``method_key``,
    ``params_key`` and ``id_key`` name the fields inside it. Defaults describe the common
    shape ``{"data": {"id": 1, "method": "...", "params": ...}}``.
    """

    data_key: str | None = "data"
    method_key: str = "method"
    params_key: str = "params"
    id_key: str = "id"

    def unwrap(self, payload: Any) -> tuple[dict[str, Any], Any]:
        """Return the inner call object and its request id (``None`` when absent).

        The id may sit inside the wrapper or on the outer envelope — devices are not
        consistent about it (``{"id": 7, "data": {"method": ...}}`` is as real as
        ``{"id": 7, "data": {"id": 7, "method": ...}}``), so both are checked before giving up.
        """
        if not isinstance(payload, dict):
            return {}, None
        inner = payload
        if self.data_key:
            nested = payload.get(self.data_key)
            if isinstance(nested, dict):
                inner = nested
        request_id = inner.get(self.id_key)
        if request_id is None:
            request_id = payload.get(self.id_key)
        return inner, request_id

    def wrap(self, inner: dict[str, Any]) -> dict[str, Any]:
        """Wrap a reply body back into the payload shape the device expects."""
        if not self.data_key:
            return inner
        return {self.data_key: inner}

    def method(self, inner: dict[str, Any]) -> str:
        value = inner.get(self.method_key)
        return value if isinstance(value, str) else ""

    def params(self, inner: dict[str, Any]) -> Any:
        return inner.get(self.params_key)
