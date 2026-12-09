"""Protocol definition for the generic JSON-over-MQTT adapter.

Registered with no vocabulary on purpose: topic pattern, method names and the identifier map
all arrive from configuration. An installation that never configures it simply never sees it
claim a hostname or parse a topic.
"""

from __future__ import annotations

from adapters.base.definition import ProtocolDefinition
from adapters.jsonmqtt.adapter import JSONMQTTAdapter

PROTOCOL_DEFINITION = ProtocolDefinition(
    name="jsonmqtt",
    adapter_class=JSONMQTTAdapter,
    server_plugin_class=None,
    adapter_config={},
    description=(
        "Generic JSON-over-MQTT device adapter: topic layout, method names and identifier "
        "maps are configuration, not code"
    ),
)

__all__ = ["PROTOCOL_DEFINITION"]
