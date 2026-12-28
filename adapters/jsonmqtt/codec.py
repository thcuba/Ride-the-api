"""Compatibility re-export; the wire format lives in :mod:`core.jsonmqtt_codec`."""

from __future__ import annotations

from core.jsonmqtt_codec import PLACEHOLDER, Envelope, TopicSchema

__all__ = ["PLACEHOLDER", "Envelope", "TopicSchema"]
