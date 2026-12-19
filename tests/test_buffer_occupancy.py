"""The buffer gauges must show what is inside the buffer, not how big it could be.

The Prometheus gauge ``ride_api_buffer_size_bytes`` used to sum every device's
``context_buffer_size`` (the configured capacity), so a Pi with 11 devices
reported a flat 5,767,168 bytes (11 x 512 KB) forever and never filled up. The
per-device stats read the durable ``MatchStats`` row, which in RAM mode is only
written on flush/delete. These tests cover the live pending-occupancy query and
the two reporting surfaces built on it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
import pytest_asyncio

from core.buffer import (
    create_buffer_store,
    dispose_memory_db,
    set_buffer_backend,
)
from core.buffer import switch_backend as switch_buffer_backend
from core.database import DatabaseManager
from core.observability import MetricsRegistry
from core.pipeline import ContextBuffer, CorrelatedPair, LearningOrchestrator
from core.server import refresh_runtime_gauges

DEVICE = "ip-192-168-1-77"
OTHER = "ip-192-168-1-78"
CAPACITY = 524288


@pytest_asyncio.fixture
async def db_manager(tmp_path):
    dm = DatabaseManager(
        core_db_url=f"sqlite+aiosqlite:///{tmp_path / 'core.db'}",
        device_db_dir=tmp_path / "device_dbs",
    )
    await dm.initialize()
    yield dm
    await dm.close()


@pytest_asyncio.fixture(autouse=True)
async def _disk_backend(tmp_path, monkeypatch):
    monkeypatch.setattr("core.buffer._settings_path", lambda: tmp_path / "runtime_settings.json")
    set_buffer_backend("disk")
    yield
    set_buffer_backend("disk")
    await dispose_memory_db()


def make_pair(pair_id: str = "pair-001", device_id: str = DEVICE, **overrides) -> CorrelatedPair:
    defaults = dict(
        pair_id=pair_id,
        device_id=device_id,
        vendor="unknown",
        protocol="https",
        method="POST",
        path="/v1/device/status",
        request_headers={"content-type": "application/json"},
        request_body={"state": "on"},
        request_query={},
        response_status=200,
        response_headers={"content-type": "application/json"},
        response_body={"ok": True},
        latency_ms=12.5,
        correlation_confidence=0.95,
        timestamp=datetime.now(UTC),
    )
    defaults.update(overrides)
    return CorrelatedPair(**defaults)


async def _add(db: DatabaseManager, pair_id: str, device_id: str = DEVICE) -> ContextBuffer:
    await db.get_or_create_device(device_id, "unknown")
    buffer = ContextBuffer(db)
    await buffer.add_pair(device_id, make_pair(pair_id, device_id))
    return buffer


async def _sizes(db: DatabaseManager, device_id: str = DEVICE) -> list[int]:
    return [entry["size"] for entry in await create_buffer_store(db).get_buffer_pairs(device_id)]


@pytest.mark.asyncio
async def test_empty_buffer_gauge_is_zero_not_the_configured_capacity(db_manager):
    reg = MetricsRegistry()
    await db_manager.get_or_create_device(DEVICE, "unknown")

    await refresh_runtime_gauges(db_manager, reg)

    assert await create_buffer_store(db_manager).get_pending_bytes() == 0
    assert reg.render().decode().count("\nride_api_buffer_size_bytes 0.0\n") == 1
    assert "ride_api_device_count 1.0\n" in reg.render().decode()
    capacity = await db_manager.get_device(DEVICE)
    assert capacity is not None
    assert capacity.context_buffer_size == CAPACITY  # noqa: PLR2004


@pytest.mark.asyncio
async def test_gauge_follows_pairs_in_and_out_on_disk(db_manager):
    reg = MetricsRegistry()
    buffer = await _add(db_manager, "pair-1")
    await buffer.add_pair(DEVICE, make_pair("pair-2"))
    sizes = await _sizes(db_manager)
    assert len(sizes) == 2  # noqa: PLR2004

    await refresh_runtime_gauges(db_manager, reg)
    assert await create_buffer_store(db_manager).get_pending_bytes() == sum(sizes)
    assert f"\nride_api_buffer_size_bytes {float(sum(sizes))}\n" in reg.render().decode()
    assert sum(sizes) < CAPACITY

    entries = await create_buffer_store(db_manager).get_buffer_pairs(DEVICE)
    await buffer.flush_selected(DEVICE, [entries[0]["id"]])
    assert await create_buffer_store(db_manager).get_pending_bytes() == sizes[1]

    await buffer.delete_entry(DEVICE, entries[1]["id"])
    assert await create_buffer_store(db_manager).get_pending_bytes() == 0

    await buffer.add_pair(DEVICE, make_pair("pair-3"))
    await buffer.flush(DEVICE)
    assert await create_buffer_store(db_manager).get_pending_bytes() == 0


@pytest.mark.asyncio
async def test_gauge_sums_across_devices_and_ignores_devices_without_traffic(db_manager):
    reg = MetricsRegistry()
    await _add(db_manager, "one")
    await _add(db_manager, "two", device_id=OTHER)
    await db_manager.get_or_create_device("never-captured", "unknown")
    expected = sum(await _sizes(db_manager)) + sum(await _sizes(db_manager, OTHER))

    await refresh_runtime_gauges(db_manager, reg)

    assert await create_buffer_store(db_manager).get_pending_bytes() == expected
    assert f"\nride_api_buffer_size_bytes {float(expected)}\n" in reg.render().decode()
    assert "ride_api_device_count 3.0\n" in reg.render().decode()


@pytest.mark.asyncio
async def test_unknown_device_has_no_pending_bytes_and_no_database_is_created(db_manager):
    store = create_buffer_store(db_manager)

    assert await store.get_pending_bytes("ghost") == 0

    assert not (db_manager.device_db_dir / f"{'ghost'}.db").exists()
    assert not (db_manager.device_db_dir / "ghost.db").exists()
    assert list(db_manager.device_db_dir.glob("*ghost*")) == []


@pytest.mark.asyncio
async def test_device_stats_report_live_pending_bytes_in_ram_mode(db_manager):
    set_buffer_backend("memory")
    buffer = await _add(db_manager, "ram-pair")
    sizes = await _sizes(db_manager)
    assert sum(sizes) > 0

    orch = LearningOrchestrator(db_manager)
    orch.initialize(MagicMock())
    stats = await orch.get_device_stats(DEVICE)
    assert stats["current_buffer_size_bytes"] == sum(sizes)

    reg = MetricsRegistry()
    await refresh_runtime_gauges(db_manager, reg)
    assert await create_buffer_store(db_manager).get_pending_bytes() == sum(sizes)
    assert f"\nride_api_buffer_size_bytes {float(sum(sizes))}\n" in reg.render().decode()

    await buffer.flush(DEVICE)
    assert (await orch.get_device_stats(DEVICE))["current_buffer_size_bytes"] == 0
    await refresh_runtime_gauges(db_manager, reg)
    assert "\nride_api_buffer_size_bytes 0.0\n" in reg.render().decode()


@pytest.mark.asyncio
async def test_device_stats_report_live_pending_bytes_in_disk_mode(db_manager):
    buffer = await _add(db_manager, "disk-pair")
    sizes = await _sizes(db_manager)
    orch = LearningOrchestrator(db_manager)
    orch.initialize(MagicMock())

    stats = await orch.get_device_stats(DEVICE)
    assert stats["current_buffer_size_bytes"] == sum(sizes)

    entries = await create_buffer_store(db_manager).get_buffer_pairs(DEVICE)
    await buffer.delete_entry(DEVICE, entries[0]["id"])
    assert (await orch.get_device_stats(DEVICE))["current_buffer_size_bytes"] == 0


@pytest.mark.asyncio
async def test_backend_switch_keeps_the_pending_bytes_without_double_counting(db_manager):
    await _add(db_manager, "carried")
    expected = await create_buffer_store(db_manager).get_pending_bytes()
    assert expected > 0

    await switch_buffer_backend(db_manager, "memory")
    assert await create_buffer_store(db_manager).get_pending_bytes() == expected

    await switch_buffer_backend(db_manager, "sqlite")
    assert await create_buffer_store(db_manager).get_pending_bytes() == expected

    reg = MetricsRegistry()
    await refresh_runtime_gauges(db_manager, reg)
    assert f"\nride_api_buffer_size_bytes {float(expected)}\n" in reg.render().decode()


@pytest.mark.asyncio
async def test_refresh_without_a_database_is_a_no_op():
    reg = MetricsRegistry()
    reg.buffer_size_bytes.set(77)
    reg.device_count.set(2)

    await refresh_runtime_gauges(None, reg)

    body = reg.render().decode()
    assert "\nride_api_buffer_size_bytes 77.0\n" in body
    assert "\nride_api_device_count 2.0\n" in body
