# ruff: noqa: PLR2004, E501 — the values below are test fixtures (21.5 degrees, siid 3), not
# domain constants; naming each one would obscure what the test asserts, and the expectation
# dicts read better on one line.
"""Generic JSON-over-MQTT adapter: mechanism only, vocabulary from configuration.

These tests deliberately use an invented device family. If the adapter needed a real vendor's
names to work, the abstraction would be wrong: the point is that the topic layout, the method
names and the identifier map all arrive as data.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path  # noqa: TC003 — used only in annotations, kept top-level for clarity

import adapters
from adapters.base.models import (
    Command,
    CommandResult,
    CommandType,
    InterceptedRequest,
    ProtocolType,
)
from adapters.jsonmqtt import JSONMQTTAdapter
from adapters.jsonmqtt.codec import Envelope, TopicSchema
from adapters.jsonmqtt.mapping import PropertyMap

TOPIC_PATTERN = "/{channel}/{device_id}/{uid}/{model}/{region}/"
MAPPING = {
    "properties": {
        "2.1": "power",
        "2.2": "mode",
        "3.1": "temperature",
        "4.1": "fan_speed",
    },
    "actions": {
        "2.5": "start",
        "2.6": "stop",
    },
    "enums": {
        "mode": {"0": "off", "1": "auto", "2": "cool"},
    },
}


def _adapter(**overrides: object) -> JSONMQTTAdapter:
    config = {
        "topic_pattern": TOPIC_PATTERN,
        "mapping": MAPPING,
        "hostnames": ["*.iot.example.test"],
    }
    config.update(overrides)
    return JSONMQTTAdapter("testvendor", config)


def _request(
    channel: str = "status",
    device_id: str = "dev-1",
    body: dict | None = None,
    topic: str | None = None,
) -> InterceptedRequest:
    return InterceptedRequest(
        device_id=device_id,
        timestamp=time.time(),
        protocol=ProtocolType.MQTT,
        topic=topic or f"/{channel}/{device_id}/uid-1/model-x/eu/",
        body=body,
    )


def _parse(adapter: JSONMQTTAdapter, channel: str, body: dict | None) -> InterceptedRequest:
    return asyncio.run(adapter.parse_request(_request(channel=channel, body=body)))


def _envelope(method: str, params: object, request_id: int = 7) -> dict:
    return {"data": {"id": request_id, "method": method, "params": params}}


# ── topic schema ─────────────────────────────────────────────────────────────────────────


def test_topic_schema_parses_placeholders() -> None:
    schema = TopicSchema(TOPIC_PATTERN)
    fields = schema.parse("/status/dev-1/uid-1/model-x/eu/")
    assert fields == {
        "channel": "status",
        "device_id": "dev-1",
        "uid": "uid-1",
        "model": "model-x",
        "region": "eu",
    }


def test_topic_schema_absorbs_extra_and_missing_slashes() -> None:
    schema = TopicSchema(TOPIC_PATTERN)
    assert schema.parse("status/dev-1/uid-1/model-x/eu") is not None
    assert schema.parse("//status//dev-1//uid-1//model-x//eu//") is not None


def test_topic_schema_rejects_a_different_shape() -> None:
    schema = TopicSchema(TOPIC_PATTERN)
    # Every segment of TOPIC_PATTERN is a placeholder, so a different word still matches:
    # literal segments are what a schema can insist on, and those must be compared.
    assert schema.parse("/status/dev-1/uid-1/") is None
    assert schema.parse(None) is None
    assert schema.parse("") is None

    literal = TopicSchema("/{channel}/{device_id}/fixed/{region}/")
    assert literal.parse("/status/dev-1/fixed/eu/") is not None
    assert literal.parse("/status/dev-1/other/eu/") is None


def test_topic_schema_formats_back() -> None:
    schema = TopicSchema(TOPIC_PATTERN)
    # Leading and trailing slashes are part of an MQTT topic: they must survive formatting.
    assert schema.format(channel="result", device_id="d", uid="u", model="m", region="eu") == (
        "/result/d/u/m/eu/"
    )
    assert TopicSchema("a/b").format() == "a/b"


# ── envelope ────────────────────────────────────────────────────────────────────────────


def test_envelope_unwraps_nested_and_flat_payloads() -> None:
    nested = Envelope()
    inner, request_id = nested.unwrap({"data": {"id": 3, "method": "get_properties", "params": []}})
    assert inner["method"] == "get_properties"
    assert request_id == 3

    flat = Envelope(data_key=None)
    inner, request_id = flat.unwrap({"id": 9, "method": "get"})
    assert inner["method"] == "get"
    assert request_id == 9


def test_envelope_handles_garbage_without_raising() -> None:
    inner, request_id = Envelope().unwrap("not a dict")
    assert inner == {}
    assert request_id is None


def test_envelope_wraps_a_reply() -> None:
    assert Envelope().wrap({"id": 1}) == {"data": {"id": 1}}
    assert Envelope(data_key=None).wrap({"id": 1}) == {"id": 1}


# ── property map ────────────────────────────────────────────────────────────────────────


def test_property_map_translates_both_directions() -> None:
    mapping = PropertyMap.from_dict(MAPPING)
    assert mapping.property_name(3, 1) == "temperature"
    assert mapping.property_name("3", "1") == "temperature"
    assert mapping.property_identifier("temperature") == (3, 1)
    assert mapping.action_name(2, 5) == "start"
    assert mapping.action_identifier("stop") == (2, 6)
    assert mapping.property_name(99, 99) is None


def test_property_map_decodes_and_encodes_enums() -> None:
    mapping = PropertyMap.from_dict(MAPPING)
    assert mapping.decode("mode", 2) == "cool"
    assert mapping.decode("mode", 9) == 9  # unknown value passes through
    assert mapping.encode("mode", "cool") == 2
    assert mapping.decode("temperature", 21.5) == 21.5  # no enum for this name


def test_property_map_survives_bad_input() -> None:
    assert PropertyMap.from_dict(None).properties == {}
    assert PropertyMap.from_dict({"properties": "nope"}).properties == {}
    assert PropertyMap.load("/nonexistent/file.json").properties == {}


def test_property_map_loads_from_a_file(tmp_path: Path) -> None:
    path = tmp_path / "map.json"
    path.write_text(json.dumps(MAPPING), encoding="utf-8")
    mapping = PropertyMap.load(path)
    assert mapping.property_name(2, 1) == "power"


def test_property_map_merge_lets_a_file_extend_the_inline_map() -> None:
    base = PropertyMap.from_dict(MAPPING)
    extra = PropertyMap.from_dict({"properties": {"9.9": "battery"}})
    merged = base.merge(extra)
    assert merged.property_name(9, 9) == "battery"
    assert merged.property_name(2, 1) == "power"


# ── parse_request ───────────────────────────────────────────────────────────────────────


def test_parse_of_a_state_channel_caches_values_and_resolves_names() -> None:
    adapter = _adapter()
    request = _request(
        channel="status",
        body={"data": {"properties_changed": [{"siid": 3, "piid": 1, "value": 21.5}]}},
    )
    parsed = asyncio.run(adapter.parse_request(request))

    assert parsed.parsed_intent is CommandType.GET_STATE
    assert parsed.device_id == "dev-1"
    state = asyncio.run(adapter.get_device_state("dev-1"))
    assert state is not None
    assert state.vendor_data["temperature"] == 21.5
    assert state.quality == "good"


def test_parse_of_a_state_dict_accepts_identifier_keys_and_enums() -> None:
    adapter = _adapter()
    request = _request(channel="props", body={"data": {"2.2": 2, "custom_key": "x"}})
    asyncio.run(adapter.parse_request(request))
    state = asyncio.run(adapter.get_device_state("dev-1"))
    assert state is not None
    assert state.vendor_data["mode"] == "cool"  # enum decoded
    assert state.vendor_data["custom_key"] == "x"  # unknown keys kept verbatim


def test_parse_of_get_properties_yields_readable_names() -> None:
    adapter = _adapter()
    request = _request(
        channel="ctrl",
        body=_envelope("get_properties", [{"siid": 3, "piid": 1}, {"siid": 8, "piid": 8}]),
    )
    parsed = asyncio.run(adapter.parse_request(request))
    assert parsed.parsed_intent is CommandType.GET_STATE
    assert parsed.parsed_params["properties"] == ["temperature", "8.8"]
    assert parsed.parsed_params["request_id"] == 7


def test_parse_of_set_properties_maps_to_a_standard_command() -> None:
    adapter = _adapter()
    request = _request(
        channel="ctrl", body=_envelope("set_properties", [{"siid": 3, "piid": 1, "value": 23}])
    )
    parsed = asyncio.run(adapter.parse_request(request))
    assert parsed.parsed_intent is CommandType.SET_TEMPERATURE
    assert parsed.parsed_params["values"] == {"temperature": 23}


def test_parse_of_an_action_uses_the_mapping() -> None:
    adapter = _adapter()
    request = _request(channel="ctrl", body=_envelope("action", {"siid": 2, "aiid": 5}))
    parsed = asyncio.run(adapter.parse_request(request))
    assert parsed.parsed_params["action"] == "start"
    assert parsed.parsed_intent is CommandType.TURN_ON


def test_parse_of_an_unknown_topic_shape_changes_nothing() -> None:
    adapter = _adapter()
    request = _request(topic="/completely/different", body=_envelope("get_properties", []))
    parsed = asyncio.run(adapter.parse_request(request))
    assert parsed.parsed_intent is CommandType.UNKNOWN
    assert parsed.parsed_params == {}


def test_parse_of_an_unknown_method_stays_unknown() -> None:
    adapter = _adapter()
    request = _request(channel="ctrl", body=_envelope("teleport", {}))
    parsed = asyncio.run(adapter.parse_request(request))
    assert parsed.parsed_intent is CommandType.UNKNOWN


# ── handle_request ──────────────────────────────────────────────────────────────────────


def _prime(adapter: JSONMQTTAdapter) -> None:
    asyncio.run(
        adapter.parse_request(
            _request(
                channel="status",
                body={
                    "data": {
                        "properties_changed": [
                            {"siid": 3, "piid": 1, "value": 21.0},
                            {"siid": 2, "piid": 2, "value": 1},
                        ]
                    }
                },
            )
        )
    )


def test_get_properties_is_answered_from_local_state() -> None:
    adapter = _adapter()
    _prime(adapter)
    request = asyncio.run(
        adapter.parse_request(
            _request(channel="ctrl", body=_envelope("get_properties", [{"siid": 3, "piid": 1}]))
        )
    )
    result = asyncio.run(adapter.handle_request(request))
    assert result.success is True
    assert result.response["values"] == {"temperature": 21.0}
    assert result.response["request_id"] == 7


def test_get_properties_without_state_asks_for_a_forward() -> None:
    adapter = _adapter()
    request = asyncio.run(
        adapter.parse_request(_request(channel="ctrl", body=_envelope("get_properties", [])))
    )
    result = asyncio.run(adapter.handle_request(request))
    assert result.success is False
    assert "forward" in (result.error or "")
    assert result.forwarded is False


def test_a_write_is_applied_and_confirmed() -> None:
    adapter = _adapter()
    request = asyncio.run(
        adapter.parse_request(
            _request(
                channel="ctrl",
                body=_envelope("set_properties", [{"siid": 3, "piid": 1, "value": 24}]),
            )
        )
    )
    result = asyncio.run(adapter.handle_request(request))
    assert result.success is True
    state = asyncio.run(adapter.get_device_state("dev-1"))
    assert state is not None
    assert state.vendor_data["temperature"] == 24


def test_an_action_is_confirmed_by_name() -> None:
    adapter = _adapter()
    request = asyncio.run(
        adapter.parse_request(
            _request(channel="ctrl", body=_envelope("action", {"siid": 2, "aiid": 6}))
        )
    )
    result = asyncio.run(adapter.handle_request(request))
    assert result.success is True
    assert result.response["action"] == "stop"


# ── responses ───────────────────────────────────────────────────────────────────────────


def test_build_response_renders_wire_items_inside_the_envelope() -> None:
    adapter = _adapter()
    request = asyncio.run(
        adapter.parse_request(
            _request(channel="ctrl", body=_envelope("get_properties", [{"siid": 3, "piid": 1}]))
        )
    )
    result = CommandResult(
        success=True, response={"values": {"temperature": 21.5}, "request_id": 7}
    )
    payload = asyncio.run(adapter.build_response(request, result))

    assert payload["data"]["id"] == 7
    assert payload["data"]["code"] == 0
    assert payload["data"]["result"] == [{"siid": 3, "piid": 1, "value": 21.5, "code": 0}]


def test_build_response_encodes_enums_back_to_wire_values() -> None:
    adapter = _adapter()
    request = asyncio.run(
        adapter.parse_request(_request(channel="ctrl", body=_envelope("get_properties", [])))
    )
    result = CommandResult(success=True, response={"values": {"mode": "cool"}, "request_id": 1})
    payload = asyncio.run(adapter.build_response(request, result))
    assert payload["data"]["result"] == [{"siid": 2, "piid": 2, "value": 2, "code": 0}]


def test_build_response_reports_an_error_payload() -> None:
    adapter = _adapter()
    request = _parse(adapter, "ctrl", _envelope("action", {}))
    payload = asyncio.run(
        adapter.build_response(request, CommandResult(success=False, error="nope"))
    )
    assert payload["data"]["code"] == -1
    assert payload["data"]["error"]["message"] == "nope"


def test_result_topic_is_rendered_only_when_configured() -> None:
    adapter = _adapter()
    request = _parse(adapter, "ctrl", _envelope("action", {}))
    assert adapter.result_topic(request) is None

    configured = _adapter(result_topic_pattern="/{channel}/{device_id}/")
    request = asyncio.run(
        configured.parse_request(_request(channel="ctrl", body=_envelope("action", {})))
    )
    assert configured.result_topic(request) == "/ctrl/dev-1/"


# ── state, info and honesty ─────────────────────────────────────────────────────────────


def test_state_goes_stale_after_the_configured_window() -> None:
    adapter = _adapter()
    _prime(adapter)
    adapter._state_timestamps["dev-1"] = datetime.now(UTC) - timedelta(hours=2)
    state = asyncio.run(adapter.get_device_state("dev-1"))
    assert state is not None
    assert state.quality == "stale"


def test_device_info_comes_from_the_topic_and_the_state() -> None:
    adapter = _adapter()
    _prime(adapter)
    info = asyncio.run(adapter.get_device_info("dev-1"))
    assert info is not None
    assert info.vendor == "testvendor"
    assert info.device_id == "dev-1"
    assert asyncio.run(adapter.get_device_info("unknown")) is None


def test_send_command_admits_it_has_no_transport() -> None:
    adapter = _adapter()
    result = asyncio.run(
        adapter.send_command("dev-1", Command(device_id="dev-1", command_type=CommandType.TURN_ON))
    )
    assert result.success is False
    assert "no transport" in (result.error or "")


def test_forward_to_cloud_points_at_the_real_forwarder() -> None:
    adapter = _adapter()
    result = asyncio.run(adapter.forward_to_cloud(_request()))
    assert result.success is False
    assert "core.cloud_forward" in (result.error or "")


def test_hostnames_come_from_configuration_not_from_code() -> None:
    adapter = _adapter(hostnames=["*.iot.example.test", "mqtt.example.test"])
    assert adapter.vendor_hostnames == ["*.iot.example.test", "mqtt.example.test"]
    assert adapter.supported_protocols == [ProtocolType.MQTT]
    assert _adapter(hostnames=[]).vendor_hostnames == []


def test_a_broken_mapping_file_is_a_warning_not_a_crash(tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    adapter = _adapter(mapping_file=str(broken))
    # The inline mapping still works, the file just contributes nothing.
    assert adapter.mapping.property_name(3, 1) == "temperature"


def test_the_adapter_is_registered_in_the_standard_registry() -> None:
    registry = adapters.register_all_adapters()
    assert registry.get_adapter("jsonmqtt") is not None
    assert "jsonmqtt" in registry.list_vendors()
