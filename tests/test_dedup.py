# ruff: noqa: PLR2004 — le soglie sono fixture di protocollo, non numeri magici.
"""A retry is not a second command.

The cache exists so that a sender retrying an id gets the answer it already got, instead of
applying the change again. What matters is that the window is short, that two devices sharing a
counter cannot collide, and that a full cache forgets the entry least likely to be retried.
"""

from __future__ import annotations

import pytest

from core.dedup import DedupCache, get_dedup_cache


class _Clock:
    """A clock a test can move without sleeping."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> _Clock:
    return _Clock()


@pytest.fixture
def cache(clock: _Clock) -> DedupCache:
    return DedupCache(ttl=60.0, clock=clock)


def test_an_unknown_id_has_no_answer(cache: DedupCache) -> None:
    assert cache.get("device-1", "req-1") is None
    assert cache.seen("device-1", "req-1") is False


def test_an_id_hands_back_the_answer_it_produced(cache: DedupCache) -> None:
    cache.put("device-1", "req-1", {"outcome": "ok"})

    assert cache.get("device-1", "req-1") == {"outcome": "ok"}
    assert cache.seen("device-1", "req-1") is True


def test_the_same_id_on_another_device_is_a_different_request(cache: DedupCache) -> None:
    cache.put("device-1", "req-1", "first")

    assert cache.get("device-2", "req-1") is None
    assert cache.get("device-1", "req-1") == "first"


def test_an_id_expires_once_its_window_closes(cache: DedupCache, clock: _Clock) -> None:
    cache.put("device-1", "req-1", "ok")

    clock.advance(59.0)
    assert cache.get("device-1", "req-1") == "ok", "still inside the window"

    clock.advance(2.0)
    assert cache.get("device-1", "req-1") is None, "the window has closed"
    assert len(cache) == 0, "an expired entry is dropped when it is read"


def test_an_id_can_be_forgotten_before_it_expires(cache: DedupCache) -> None:
    cache.put("device-1", "req-1", "ok")
    cache.forget("device-1", "req-1")

    assert cache.get("device-1", "req-1") is None
    cache.forget("device-1", "req-1"), "forgetting twice is not an error"


def test_clearing_drops_every_id(cache: DedupCache) -> None:
    cache.put("device-1", "req-1", "a")
    cache.put("device-2", "req-2", "b")
    cache.clear()

    assert len(cache) == 0


def test_a_numeric_id_and_its_string_are_the_same_request(cache: DedupCache) -> None:
    """Senders disagree about whether an id is a number or a string; it is one id."""
    cache.put("device-1", 42, "ok")

    assert cache.get("device-1", "42") == "ok"
    assert cache.seen("device-1", 42) is True


def test_a_full_cache_forgets_the_entry_closest_to_expiry(clock: _Clock) -> None:
    cache = DedupCache(ttl=60.0, max_entries=2, clock=clock)

    cache.put("device-1", "oldest", "a")
    clock.advance(10.0)
    cache.put("device-1", "newer", "b")
    clock.advance(10.0)
    cache.put("device-1", "newest", "c")

    assert len(cache) == 2
    assert cache.get("device-1", "oldest") is None, "the least likely to be retried is gone"
    assert cache.get("device-1", "newer") == "b"
    assert cache.get("device-1", "newest") == "c"


def test_a_full_cache_prefers_purging_expired_entries(clock: _Clock) -> None:
    cache = DedupCache(ttl=10.0, max_entries=2, clock=clock)

    cache.put("device-1", "req-1", "a")
    cache.put("device-1", "req-2", "b")
    clock.advance(11.0)
    cache.put("device-1", "req-3", "c")

    assert len(cache) == 1, "the expired entries went first, nothing live was evicted"
    assert cache.get("device-1", "req-3") == "c"


def test_the_process_wide_cache_is_a_singleton() -> None:
    assert get_dedup_cache() is get_dedup_cache()
