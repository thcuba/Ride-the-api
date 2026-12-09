"""Generic adapter for devices that speak JSON over MQTT.

The mechanism lives here; the vocabulary (topic layout, method names, identifier map) is
configuration, so a new device family never needs a code change.
"""

from __future__ import annotations

from adapters.jsonmqtt.adapter import JSONMQTTAdapter
from adapters.jsonmqtt.codec import Envelope, TopicSchema
from adapters.jsonmqtt.definition import PROTOCOL_DEFINITION
from adapters.jsonmqtt.mapping import PropertyMap

__all__ = ["PROTOCOL_DEFINITION", "Envelope", "JSONMQTTAdapter", "PropertyMap", "TopicSchema"]
