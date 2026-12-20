"""Genuine robot exchanges fill the learning buffer, with live occupancy and safe capture.

The MOVA connector is exercised against a synthetic broker client and the real shipped
``mova-dreame`` profile. Only synthetic device ids, hosts, commands and secrets appear here.
"""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import select

import core.connectors as connectors_package
import core.server as server_module
from core.buffer import (
    create_buffer_store,
    dispose_memory_db,
    set_buffer_backend,
)
from core.buffer import switch_backend as switch_buffer_backend
from core.connectors.base import ConnectorExchange
from core.connectors.capture import CaptureRequest, ConnectorCaptureBridge, ExchangeTracker
from core.connectors.mova import MovaConnector, MovaRobotSpec
from core.cycle_history import configure_cycle_store
from core.database import DatabaseManager, SessionCache
from core.device_catalog import CommandOutcome, configure_catalog
from core.device_profile import load_profile, profiles_dir
from core.observability import MetricsRegistry
from core.pipeline import LearningOrchestrator
from core.redaction import REDACTED
from core.server import refresh_runtime_gauges

DEVICE = "mova-synthetic-1"
CAPACITY = 524288
OTHER_CAPACITY = 900000
HTTP_OK = 200
HTTP_BAD_REQUEST = 400


class _FakeMessage:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.topic = ""


class _Reason:
    def __init__(self, value: int) -> None:
        self.value = value


class _FakeClient:
    """A paho-shaped broker client that answers published commands synchronously."""

    def __init__(self, spec: MovaRobotSpec) -> None:
        self.spec = spec
        self.published: list[tuple[str, dict[str, Any]]] = []
        self.subscriptions: list[str] = []
        self.on_connect: Any = None
        self.on_disconnect: Any = None
        self.on_message: Any = None
        self.answer_data: dict[str, Any] | None = None
        self.answer_code: int | None = 0
        self.silent = False

    def connect(self, host: str, port: int, keepalive: int = 60) -> None:  # noqa: ARG002
        self.connected_to = (host, port)

    def loop_start(self) -> None:
        self.loop_started = True

    def loop_stop(self) -> None:
        self.loop_stopped = True

    def disconnect(self) -> None:
        self.disconnected = True

    def subscribe(self, topic: str, qos: int = 0) -> None:  # noqa: ARG002
        self.subscriptions.append(topic)

    def publish(self, topic: str, payload: str, qos: int = 0) -> None:  # noqa: ARG002
        envelope = json.loads(payload)
        self.published.append((topic, envelope))
        if self.silent:
            return
        if self.answer_data is not None:
            reply = {"id": envelope["id"], "did": envelope["did"], "data": self.answer_data}
        else:
            reply = {
                "id": envelope["id"],
                "did": envelope["did"],
                "data": {
                    "id": envelope["id"],
                    "result": {"did": envelope["did"], "code": self.answer_code},
                },
            }
        self.deliver(reply)

    def deliver(self, payload: dict[str, Any]) -> None:
        if self.on_message is not None:
            self.on_message(self, None, _FakeMessage(json.dumps(payload).encode("utf-8")))

    def connect_ok(self) -> None:
        if self.on_connect is not None:
            self.on_connect(self, None, None, _Reason(0), None)


def _robot() -> tuple[MovaConnector, _FakeClient]:
    """Connect the real MOVA connector and shipped profile to a synthetic broker."""
    spec = MovaRobotSpec(
        device_id=DEVICE,
        did=12345,
        host="192.0.2.10",
        port=19974,
        name="Synthetic Vacuum",
        model="TestModel",
    )
    client = _FakeClient(spec)
    profile = load_profile(profiles_dir() / "mova-dreame.json")
    connector = MovaConnector(spec, profile=profile, client_factory=lambda _spec: client)
    connector._client = client
    client.on_connect = connector._on_connect
    client.on_disconnect = connector._on_disconnect
    client.on_message = connector._on_message
    client.connect(spec.host, spec.port)
    client.loop_start()
    client.connect_ok()
    return connector, client


def _exchange(  # noqa: PLR0913
    device_id: str,
    *,
    method: str = "action",
    request: Any = None,
    response: Any = None,
    response_code: int | None = 0,
    latency_ms: float = 5.0,
) -> ConnectorExchange:
    return ConnectorExchange(
        device_id=device_id,
        vendor="MOVA",
        protocol="mova-mqtt",
        method=method,
        request=request if request is not None else {"method": method, "params": ["synthetic"]},
        response=response if response is not None else {"data": {"result": {"code": 0}}},
        latency_ms=latency_ms,
        connector="mova",
        name="Synthetic Robot",
        model="TestModel",
        response_code=response_code,
    )


@pytest_asyncio.fixture
async def db_manager(tmp_path):
    manager = DatabaseManager(
        core_db_url=f"sqlite+aiosqlite:///{tmp_path / 'core.db'}",
        device_db_dir=tmp_path / "device_dbs",
    )
    await manager.initialize()
    try:
        yield manager
    finally:
        await manager.close()


@pytest_asyncio.fixture(autouse=True)
async def _isolated_runtime(tmp_path, monkeypatch):
    configure_catalog(tmp_path / "catalog.json")
    configure_cycle_store(tmp_path / "cycles.json")
    monkeypatch.setattr("core.buffer._settings_path", lambda: tmp_path / "runtime_settings.json")
    monkeypatch.setattr(LearningOrchestrator, "_auto_load_patterns", lambda _self: None)
    set_buffer_backend("disk")
    await dispose_memory_db()
    try:
        yield
    finally:
        set_buffer_backend("disk")
        await dispose_memory_db()


@pytest_asyncio.fixture
async def orchestrator(db_manager):
    learning = LearningOrchestrator(db_manager)
    learning.initialize(MagicMock())
    try:
        yield learning
    finally:
        await learning.cancel_background_flushes()


async def _assert_live_occupancy(db_manager, orchestrator, expected_bytes: int) -> None:
    assert await create_buffer_store(db_manager).get_pending_bytes() == expected_bytes
    stats = await orchestrator.get_device_stats(DEVICE)
    assert stats["current_buffer_size_bytes"] == expected_bytes
    registry = MetricsRegistry()
    await refresh_runtime_gauges(db_manager, registry)
    rendered = registry.render().decode()
    assert f"\nride_api_buffer_size_bytes {float(expected_bytes)}\n" in rendered
    assert "\nride_api_device_count 1.0\n" in rendered


def _assert_mova_entry_fields(refused: dict[str, Any], accepted: dict[str, Any], code: int) -> None:
    assert refused["protocol"] == "mova-mqtt"
    assert refused["method"] == "action"
    assert refused["path"] == "/connector/mova/action"
    assert refused["request_headers"] == {"content-type": "application/json"}
    assert refused["response_headers"] == {"content-type": "application/json"}
    assert refused["request_query"] == {}
    assert refused["request_body"]["method"] == "action"
    assert refused["request_body"]["params"] == {
        "did": "12345",
        "siid": 2,
        "aiid": 1,
        "in": [],
    }
    assert refused["response_status"] == HTTP_BAD_REQUEST
    assert refused["response_body"]["data"]["result"]["code"] == code
    assert refused["response_body"]["id"] == refused["request_body"]["id"]
    assert refused["latency_ms"] >= 0
    assert refused["enrichment"] == {
        "source": "connector",
        "connector": "mova",
        "transport": "mqtt",
    }
    assert accepted["method"] == "set_properties"
    assert accepted["path"] == "/connector/mova/set_properties"
    assert accepted["request_body"]["params"] == [
        {"did": "12345", "siid": 4, "piid": 23, "value": "mop"}
    ]
    assert accepted["response_status"] == HTTP_OK
    assert accepted["response_body"]["data"]["result"]["code"] == 0
    assert accepted["latency_ms"] >= 0
    assert accepted["pair_id"] != refused["pair_id"]


@pytest.mark.asyncio
async def test_genuine_mova_replies_fill_the_learning_buffer_and_live_gauges(
    db_manager, orchestrator
) -> None:
    connector, client = _robot()
    bridge = ConnectorCaptureBridge(orchestrator, asyncio.get_running_loop())
    published_before = len(client.published)
    connector.set_exchange_recorder(bridge.submit)
    try:
        refused_code = 7
        client.answer_code = refused_code
        assert connector._handle_command("start", None)[0] is CommandOutcome.REFUSED
        client.answer_code = 0
        assert connector._handle_command("set_mode", "mop")[0] is CommandOutcome.OK

        await bridge.wait_idle()
        assert bridge.stats() == {
            "queued": 0,
            "accepted": 2,
            "captured": 2,
            "buffered": 2,
            "ignored": 0,
            "failed": 0,
            "dropped": 0,
        }

        entries = await create_buffer_store(db_manager).get_buffer_pairs(DEVICE)
        assert len(entries) == len(client.published) - published_before
        refused, accepted = entries[0]["pair"], entries[1]["pair"]
        _assert_mova_entry_fields(refused, accepted, refused_code)

        pending = sum(entry["size"] for entry in entries)
        assert pending > 0
        assert await create_buffer_store(db_manager).get_pending_bytes(DEVICE) == pending

        device = await db_manager.get_device(DEVICE)
        assert device is not None
        assert device.vendor == "MOVA"
        assert device.device_type == "vacuum"
        assert device.name == "Synthetic Vacuum"
        assert device.mode == "learning"
        assert device.context_buffer_size == CAPACITY

        await _assert_live_occupancy(db_manager, orchestrator, pending)
        stats = await orchestrator.get_device_stats(DEVICE)
        assert stats["total_requests"] == 0
        assert stats["local_hits"] == 0
        assert stats["cloud_misses"] == 0
        assert stats["errors"] == 0
        assert stats["patterns_learned"] == 0
        assert stats["buffer_flushes"] == 0
        assert stats["vendor"] == "MOVA"
        assert stats["name"] == "Synthetic Vacuum"
        tracker_stats = await orchestrator.tracker.get_stats(DEVICE)
        assert tracker_stats["total_requests"] == 0
        assert tracker_stats["local_hits"] == 0
        assert tracker_stats["cloud_misses"] == 0
        assert tracker_stats["errors"] == 0
    finally:
        await bridge.aclose()


@pytest.mark.asyncio
async def test_switching_to_memory_keeps_in_flight_pairs_and_new_captures(
    db_manager, orchestrator
) -> None:
    connector, client = _robot()
    bridge = ConnectorCaptureBridge(orchestrator, asyncio.get_running_loop())
    published_before = len(client.published)
    connector.set_exchange_recorder(bridge.submit)
    try:
        assert connector._handle_command("start", None)[0] is CommandOutcome.OK
        await bridge.wait_idle()
        before = await create_buffer_store(db_manager).get_buffer_pairs(DEVICE)
        assert len(before) == 1

        switched = await switch_buffer_backend(
            db_manager, "memory", rebind=orchestrator.rebind_buffer_store
        )
        assert switched == {"backend": "memory", "from": "disk", "devices": 1, "pairs": 1}
        assert await create_buffer_store(db_manager, backend="disk").get_buffer_pairs(DEVICE) == []

        migrated = await create_buffer_store(db_manager).get_buffer_pairs(DEVICE)
        assert len(migrated) == 1
        assert migrated[0]["pair"] == before[0]["pair"]
        assert migrated[0]["size"] == before[0]["size"]

        client.answer_code = 0
        assert connector._handle_command("set_fan_speed", 2)[0] is CommandOutcome.OK
        await bridge.wait_idle()
        entries = await create_buffer_store(db_manager).get_buffer_pairs(DEVICE)
        assert len(entries) == len(client.published) - published_before
        assert entries[0]["pair"]["pair_id"] == before[0]["pair"]["pair_id"]
        assert entries[1]["pair"]["pair_id"] != entries[0]["pair"]["pair_id"]
        assert entries[1]["pair"]["method"] == "set_properties"
        assert entries[1]["pair"]["request_body"]["params"] == [
            {"did": "12345", "siid": 4, "piid": 4, "value": 2}
        ]

        pending = sum(entry["size"] for entry in entries)
        await _assert_live_occupancy(db_manager, orchestrator, pending)
    finally:
        await bridge.aclose()


@pytest.mark.asyncio
async def test_detaching_and_closing_stop_capture_without_affecting_commands(
    db_manager, orchestrator
) -> None:
    connector, client = _robot()
    recorder = ConnectorCaptureBridge(orchestrator, asyncio.get_running_loop())
    connector.set_exchange_recorder(recorder.submit)
    try:
        assert connector._handle_command("start", None)[0] is CommandOutcome.OK
        await recorder.wait_idle()
        assert recorder.stats()["accepted"] == 1

        connector.set_exchange_recorder(None)
        published = len(client.published)
        assert connector._handle_command("stop", None)[0] is CommandOutcome.OK
        assert len(client.published) == published + 1
        await recorder.wait_idle()
        assert recorder.stats()["accepted"] == 1
        assert len(await create_buffer_store(db_manager).get_buffer_pairs(DEVICE)) == 1
    finally:
        await recorder.aclose()

    saved_submit = recorder.submit
    await recorder.aclose()
    assert saved_submit(_exchange(DEVICE)) is False
    assert recorder.stats() == {
        "queued": 0,
        "accepted": 1,
        "captured": 1,
        "buffered": 1,
        "ignored": 0,
        "failed": 0,
        "dropped": 0,
    }
    assert len(await create_buffer_store(db_manager).get_buffer_pairs(DEVICE)) == 1


@pytest.mark.asyncio
async def test_passthrough_uninitialized_blank_and_per_device_buffers(db_manager, orchestrator):
    passthrough_id = "mova-synthetic-passthrough"
    await db_manager.get_or_create_device(
        passthrough_id, "MOVA", device_type="vacuum", name="Synthetic Passthrough"
    )
    await db_manager.update_device_mode(passthrough_id, "passthrough")
    result = await orchestrator.capture_connector_exchange(
        _exchange(passthrough_id, request={"method": "action", "params": {"token": "raw"}})
    )
    assert result == {"action": "ignored", "reason": "passthrough"}
    passthrough = await db_manager.get_device(passthrough_id)
    assert passthrough is not None
    assert passthrough.mode == "passthrough"
    assert passthrough.vendor == "MOVA"
    assert passthrough.device_type == "vacuum"
    assert passthrough.name == "Synthetic Passthrough"
    assert passthrough_id not in orchestrator.buffer
    assert await create_buffer_store(db_manager).get_pending_bytes(passthrough_id) == 0

    uninitialized = LearningOrchestrator(db_manager)
    assert await uninitialized.capture_connector_exchange(_exchange("mova-never-initialized")) == {
        "action": "ignored",
        "reason": "not_initialized",
    }
    assert await orchestrator.capture_connector_exchange(_exchange("")) == {
        "action": "ignored",
        "reason": "device_not_found",
    }
    assert await orchestrator.capture_connector_exchange(_exchange("   ")) == {
        "action": "ignored",
        "reason": "device_not_found",
    }
    assert "mova-never-initialized" not in [d["device_id"] for d in await db_manager.list_devices()]

    first_id = "mova-synthetic-a"
    second_id = "mova-synthetic-b"
    await db_manager.get_or_create_device(second_id, "unknown", device_type="unknown", name="Keep")
    await db_manager.update_device_context_buffer_size(second_id, OTHER_CAPACITY)
    first_result = await orchestrator.capture_connector_exchange(
        _exchange(first_id, request={"method": "action", "params": ["first"]})
    )
    second_result = await orchestrator.capture_connector_exchange(
        _exchange(
            second_id,
            method="set_properties",
            request={"method": "set_properties", "params": ["second"]},
        )
    )
    third_result = await orchestrator.capture_connector_exchange(
        _exchange(
            second_id,
            method="set_properties",
            request={"method": "set_properties", "params": ["third"]},
        )
    )
    assert first_result["action"] == "buffered_for_learning"
    assert second_result["action"] == "buffered_for_learning"
    assert third_result["action"] == "buffered_for_learning"

    second = await db_manager.get_device(second_id)
    assert second is not None
    assert second.vendor == "unknown"
    assert second.device_type == "unknown"
    assert second.name == "Keep"
    assert second.context_buffer_size == OTHER_CAPACITY
    assert orchestrator.buffer[first_id] is not orchestrator.buffer[second_id]
    assert orchestrator.buffer[first_id].max_size_bytes == CAPACITY
    assert orchestrator.buffer[second_id].max_size_bytes == OTHER_CAPACITY
    assert orchestrator._pipelines[first_id] is not orchestrator._pipelines[second_id]
    assert await create_buffer_store(db_manager).get_pending_bytes(first_id) > 0
    assert await create_buffer_store(db_manager).get_pending_bytes(second_id) > 0
    assert await create_buffer_store(db_manager).get_pending_bytes() == sum(
        entry["size"]
        for entry in await create_buffer_store(db_manager).get_buffer_pairs(first_id)
        + await create_buffer_store(db_manager).get_buffer_pairs(second_id)
    )
    first_stats = await orchestrator.get_device_stats(first_id)
    second_stats = await orchestrator.get_device_stats(second_id)
    assert first_stats["current_buffer_size_bytes"] == await create_buffer_store(
        db_manager
    ).get_pending_bytes(first_id)
    assert second_stats["current_buffer_size_bytes"] == await create_buffer_store(
        db_manager
    ).get_pending_bytes(second_id)
    assert first_stats["total_requests"] == second_stats["total_requests"] == 0
    assert await orchestrator.capture_connector_exchange(_exchange("")) == {
        "action": "ignored",
        "reason": "device_not_found",
    }


@pytest.mark.asyncio
async def test_captured_secrets_are_redacted_without_mutating_genuine_replies(
    db_manager, orchestrator
) -> None:
    connector, client = _robot()
    bridge = ConnectorCaptureBridge(orchestrator, asyncio.get_running_loop())
    received: list[ConnectorExchange] = []

    def record(exchange: ConnectorExchange) -> bool:
        received.append(exchange)
        return bridge.submit(exchange)

    connector.set_exchange_recorder(record)
    session_secret = "SYNTHETIC-SESSION-VALUE"
    api_secret = "SYNTHETIC-API-VALUE"
    answer_data = {
        "sessionToken": session_secret,
        "nested": {"api_key": api_secret},
        "value": "retained",
    }
    client.answer_data = answer_data
    payload = connector._envelope(
        "action",
        {
            "sessionToken": session_secret,
            "nested": {"api_key": api_secret},
            "value": "retained",
        },
    )
    try:
        reply = connector._send(payload)
        await bridge.wait_idle()

        assert received[0].request == payload
        assert received[0].response == {
            "id": payload["id"],
            "did": payload["did"],
            "data": answer_data,
        }
        assert reply == received[0].response
        assert client.answer_data is answer_data
        assert answer_data["sessionToken"] == session_secret

        entries = await create_buffer_store(db_manager).get_buffer_pairs(DEVICE)
        assert len(entries) == 1
        stored = entries[0]["pair"]
        request_body = stored["request_body"]
        assert request_body["params"]["sessionToken"] == REDACTED
        assert request_body["params"]["nested"]["api_key"] == REDACTED
        assert request_body["params"]["value"] == "retained"
        response_body = stored["response_body"]
        assert response_body["data"]["sessionToken"] == REDACTED
        assert response_body["data"]["nested"]["api_key"] == REDACTED
        assert response_body["data"]["value"] == "retained"
        persisted = json.dumps(stored)
        assert session_secret not in persisted
        assert api_secret not in persisted

        async with db_manager.device_session(DEVICE) as session:
            rows = (
                (
                    await session.execute(
                        select(SessionCache).where(SessionCache.device_id == DEVICE)
                    )
                )
                .scalars()
                .all()
            )
        assert len(rows) == 1
        row = rows[0]
        assert row.correlated is True
        assert row.response_status == HTTP_OK
        assert row.response_body["data"]["sessionToken"] == REDACTED
        assert row.response_body["data"]["nested"]["api_key"] == REDACTED
        assert row.response_body["data"]["value"] == "retained"
        assert row.body["params"]["sessionToken"] == REDACTED
        assert session_secret not in json.dumps(row.body)
        assert api_secret not in json.dumps(row.response_body)
    finally:
        await bridge.aclose()


@pytest.mark.asyncio
async def test_capture_failures_are_sanitized_and_the_worker_survives(
    db_manager, orchestrator, monkeypatch, caplog
) -> None:
    secret = "SYNTHETIC-PRIVATE-VALUE"
    original = orchestrator.capture_connector_exchange
    calls = 0

    async def flaky(exchange: ConnectorExchange) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError(f"database rejected {secret}")
        return await original(exchange)

    monkeypatch.setattr(orchestrator, "capture_connector_exchange", flaky)
    recorder = ConnectorCaptureBridge(orchestrator, asyncio.get_running_loop())
    try:
        first = _exchange("mova-synthetic-retry", request={"method": "action", "params": ["one"]})
        second = _exchange("mova-synthetic-retry", request={"method": "action", "params": ["two"]})
        with caplog.at_level(logging.WARNING, logger="core.connectors.capture"):
            assert recorder.submit(first) is True
            assert recorder.submit(second) is True
            await recorder.wait_idle()
        assert recorder.stats() == {
            "queued": 0,
            "accepted": 2,
            "captured": 1,
            "buffered": 1,
            "ignored": 0,
            "failed": 1,
            "dropped": 0,
        }
        messages = [r.getMessage() for r in caplog.records if r.name == "core.connectors.capture"]
        assert messages == ["Connector capture failed for mova-synthetic-retry"]
        assert secret not in caplog.text
        entries = await create_buffer_store(db_manager).get_buffer_pairs("mova-synthetic-retry")
        assert len(entries) == 1
        assert entries[0]["pair"]["request_body"]["params"] == ["two"]
    finally:
        await recorder.aclose()


@pytest.mark.asyncio
async def test_a_full_capture_queue_drops_without_blocking_and_warns_once(
    orchestrator, monkeypatch, caplog
) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    async def gated(_exchange: ConnectorExchange) -> dict[str, Any]:
        entered.set()
        await release.wait()
        return {"action": "buffered_for_learning", "pair_id": "synthetic-pair"}

    monkeypatch.setattr(orchestrator, "capture_connector_exchange", gated)
    recorder = ConnectorCaptureBridge(orchestrator, asyncio.get_running_loop(), max_queue=1)
    try:
        assert recorder.submit(_exchange("mova-synthetic-q", request={"order": 1})) is True
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert recorder.submit(_exchange("mova-synthetic-q", request={"order": 2})) is True
        with caplog.at_level(logging.WARNING, logger="core.connectors.capture"):
            assert recorder.submit(_exchange("mova-synthetic-q", request={"order": 3})) is False
            assert recorder.submit(_exchange("mova-synthetic-q", request={"order": 4})) is False
        assert recorder.stats() == {
            "queued": 1,
            "accepted": 2,
            "captured": 0,
            "buffered": 0,
            "ignored": 0,
            "failed": 0,
            "dropped": 2,
        }
        messages = [r.getMessage() for r in caplog.records if r.name == "core.connectors.capture"]
        assert messages == ["Connector capture queue is full; dropping exchanges"]
    finally:
        release.set()
        await asyncio.wait_for(recorder.wait_idle(), timeout=5)
        await recorder.aclose()
    assert recorder.stats() == {
        "queued": 0,
        "accepted": 2,
        "captured": 2,
        "buffered": 2,
        "ignored": 0,
        "failed": 0,
        "dropped": 2,
    }


def _tracker_details(request_id: Any = 7) -> Any:
    return CaptureRequest(
        device_id=DEVICE,
        reply_topic="/recv/synthetic/",
        request_id=request_id,
        method="action",
        request={"id": request_id, "method": "action"},
        protocol="homeassistant-mqtt",
        connector="homeassistant",
    )


def test_exchange_tracker_requires_confirmed_publish_and_exact_typed_reply() -> None:
    captured: list[ConnectorExchange] = []
    tracker = ExchangeTracker(captured.append)
    owner = object()
    token = tracker.reserve(owner, _tracker_details(7))
    assert token is not None
    tracker.resolve(
        owner,
        reply_topic="/recv/synthetic/",
        request_id="7",
        reply={"id": "7", "data": {"result": "wrong type"}},
    )
    tracker.resolve(
        owner,
        reply_topic="/status/synthetic/",
        request_id=7,
        reply={"id": 7, "data": {"result": "wrong topic"}},
    )
    assert captured == []
    tracker.confirm(token)
    tracker.resolve(
        owner,
        reply_topic="/recv/synthetic/",
        request_id=7,
        reply={"id": 7, "data": {"result": "held"}},
    )
    assert [item.response["data"]["result"] for item in captured] == ["held"]
    tracker.resolve(
        owner,
        reply_topic="/recv/synthetic/",
        request_id=7,
        reply={"id": 7, "data": {"result": "duplicate"}},
    )
    assert len(captured) == 1


def test_exchange_tracker_holds_reply_until_confirm_or_drops_on_cancel() -> None:
    captured: list[ConnectorExchange] = []
    tracker = ExchangeTracker(captured.append)
    owner = object()
    first = tracker.reserve(owner, _tracker_details(11))
    assert first is not None
    tracker.resolve(
        owner,
        reply_topic="/recv/synthetic/",
        request_id=11,
        reply={"id": 11, "data": {"result": "synchronous"}},
    )
    assert captured == []
    tracker.confirm(first)
    assert [item.request["id"] for item in captured] == [11]
    second = tracker.reserve(owner, _tracker_details(12))
    assert second is not None
    tracker.resolve(
        owner,
        reply_topic="/recv/synthetic/",
        request_id=12,
        reply={"id": 12, "data": {"result": "refused"}},
    )
    tracker.cancel(second)
    assert [item.request["id"] for item in captured] == [11]


def test_exchange_tracker_deduplicates_overlap_but_keeps_distinct_replies() -> None:
    captured: list[ConnectorExchange] = []
    tracker = ExchangeTracker(captured.append, duplicate_window=10.0)
    first_owner, second_owner = object(), object()
    first = tracker.reserve(first_owner, _tracker_details(21))
    second = tracker.reserve(second_owner, _tracker_details(21))
    assert first is not None
    assert second is not None
    tracker.confirm(first)
    tracker.confirm(second)
    reply = {"id": 21, "data": {"result": "same"}}
    tracker.resolve(first_owner, reply_topic="/recv/synthetic/", request_id=21, reply=reply)
    tracker.resolve(second_owner, reply_topic="/recv/synthetic/", request_id=21, reply=reply)
    assert len(captured) == 1
    third = tracker.reserve(first_owner, _tracker_details(22))
    assert third is not None
    tracker.confirm(third)
    tracker.resolve(
        first_owner,
        reply_topic="/recv/synthetic/",
        request_id=22,
        reply={"id": 22, "data": {"result": "different"}},
    )
    assert [item.request["id"] for item in captured] == [21, 22]


class _LifecycleConnector:
    name = "synthetic-lifecycle"

    def __init__(self, events: list[str], first: ConnectorExchange) -> None:
        self.events = events
        self.first = first
        self.recorder: Any = None
        self.start_recorder: Any = None
        self.stop_recorder: Any = None

    def set_exchange_recorder(self, recorder: Any) -> None:
        self.events.append("attach" if recorder is not None else "detach")
        self.recorder = recorder

    def start(self) -> None:
        self.events.append("start")
        self.start_recorder = self.recorder
        assert callable(self.recorder)
        assert self.recorder(self.first) is True

    def stop(self) -> None:
        self.events.append("stop")
        self.stop_recorder = self.recorder


@pytest.mark.asyncio
async def test_server_attaches_capture_before_start_and_drains_on_shutdown(
    db_manager, orchestrator, monkeypatch
) -> None:
    events: list[str] = []
    first_device = "mova-lifecycle-one"
    second_device = "mova-lifecycle-two"
    connector = _LifecycleConnector(
        events,
        _exchange(first_device, request={"method": "action", "params": ["during-start"]}),
    )
    monkeypatch.setattr(server_module, "orchestrator", orchestrator)
    monkeypatch.setattr(server_module, "connectors", [])
    monkeypatch.setattr(server_module, "connector_capture", None)
    monkeypatch.setattr(connectors_package, "build_connectors", lambda _section: [connector])
    try:
        await server_module._start_connectors(SimpleNamespace(connectors=object()))
        bridge = server_module.connector_capture
        assert isinstance(bridge, ConnectorCaptureBridge)
        assert server_module.connectors == [connector]
        assert events == ["attach", "start"]
        assert connector.start_recorder is not None
        assert connector.start_recorder(
            _exchange(second_device, request={"method": "action", "params": ["after-start"]})
        )
        await server_module._stop_connectors()
        assert events == ["attach", "start", "detach", "stop"]
        assert connector.stop_recorder is None
        assert server_module.connectors == []
        assert server_module.connector_capture is bridge
        await server_module._drain_capture()
        assert server_module.connector_capture is None
        assert (
            connector.start_recorder(
                _exchange("mova-late", request={"method": "action", "params": ["too-late"]})
            )
            is False
        )
        assert bridge.stats() == {
            "queued": 0,
            "accepted": 2,
            "captured": 2,
            "buffered": 2,
            "ignored": 0,
            "failed": 0,
            "dropped": 0,
        }
        store = create_buffer_store(db_manager)
        assert await store.get_pending_bytes(first_device) > 0
        assert await store.get_pending_bytes(second_device) > 0
        assert await store.get_pending_bytes("mova-late") == 0
        assert first_device in [d["device_id"] for d in await db_manager.list_devices()]
        assert second_device in [d["device_id"] for d in await db_manager.list_devices()]
        assert "mova-late" not in [d["device_id"] for d in await db_manager.list_devices()]
    finally:
        await server_module._stop_connectors()
        await server_module._drain_capture()


@pytest.mark.asyncio
async def test_failed_connector_start_does_not_close_shared_capture(
    orchestrator, monkeypatch
) -> None:
    events: list[str] = []
    first = _LifecycleConnector(events, _exchange("mova-first", request={"method": "action"}))

    class _FailingConnector(_LifecycleConnector):
        def start(self) -> None:
            self.events.append("start-failed")
            raise RuntimeError("synthetic start failure")

    second = _FailingConnector(events, _exchange("mova-second", request={"method": "action"}))
    monkeypatch.setattr(server_module, "orchestrator", orchestrator)
    monkeypatch.setattr(server_module, "connectors", [])
    monkeypatch.setattr(server_module, "connector_capture", None)
    monkeypatch.setattr(connectors_package, "build_connectors", lambda _section: [first, second])
    try:
        await server_module._start_connectors(SimpleNamespace(connectors=object()))
        bridge = server_module.connector_capture
        assert isinstance(bridge, ConnectorCaptureBridge)
        assert server_module.connectors == [first]
        assert second.recorder is None
        assert events == ["attach", "start", "attach", "start-failed", "detach", "stop"]
        assert first.recorder is not None
        assert first.recorder(
            _exchange("mova-after-failure", request={"method": "action", "params": ["ok"]})
        )
        await server_module._stop_connectors()
        await server_module._drain_capture()
        assert bridge.stats()["captured"] == len([first, second])
    finally:
        await server_module._stop_connectors()
        await server_module._drain_capture()
