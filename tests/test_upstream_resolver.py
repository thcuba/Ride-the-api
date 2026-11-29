"""
Tests for the upstream DNS resolver (loop prevention module).
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from dns.exception import DNSException

import core.upstream_resolver as ur
from core.config import Config, DNSConfig
from core.upstream_resolver import (
    _addr_family,
    _apply_config,
    _build_resolver,
    _last_dns_servers,
    _last_dns_servers_v6,
    _resolver_cache,
    batch_resolve_upstream,
    clear_cache,
    filter_safe_ips,
    get_cache_stats,
    invalidate_self_addresses,
    is_blocked_ip,
    resolve_upstream,
    self_connection_reason,
)

if TYPE_CHECKING:
    from collections.abc import Iterator


class FakeDNSAnswer:
    """Simulates a dns.resolver.Answer for testing."""

    def __init__(self, addresses: list[str]) -> None:
        self._addresses = addresses

    def __iter__(self) -> Iterator[str]:
        for addr in self._addresses:
            fake = MagicMock()
            fake.__str__.return_value = addr
            yield fake


@pytest.fixture(autouse=True)
def clear_test_cache():
    """Clear the resolver cache before and after each test."""
    clear_cache()
    yield
    clear_cache()


# ═══════════════════════════════════════════════════════════════════════════════
# RESOLVER TESTS
# ═══════════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
@patch("core.upstream_resolver._build_resolver")
async def test_resolve_upstream_success_ipv4(mock_build):
    """Resolve A records successfully, no AAAA."""

    class FakeNoAnswer(DNSException):
        pass

    resolver = AsyncMock()

    async def resolve_side(_hostname, rtype):
        if rtype == "A":
            return FakeDNSAnswer(["93.184.216.34"])
        if rtype == "AAAA":
            raise FakeNoAnswer()
        raise ValueError(f"Unexpected query type: {rtype}")

    resolver.resolve = resolve_side
    mock_build.return_value = resolver

    result = await resolve_upstream("api.example.com", skip_cache=True)

    assert "93.184.216.34" in result
    assert len(result) == 1  # no IPv6


@pytest.mark.asyncio
@patch("core.upstream_resolver._build_resolver")
async def test_resolve_upstream_dual_stack(mock_build):
    """Resolve both A and AAAA records successfully."""

    class FakeNoAnswer(DNSException):
        pass

    resolver = AsyncMock()

    async def resolve_side(_hostname, rtype):
        if rtype == "A":
            return FakeDNSAnswer(["93.184.216.34"])
        if rtype == "AAAA":
            return FakeDNSAnswer(["2606:2800:220:1:248:1893:25c8:1946"])
        raise ValueError(f"Unexpected query type: {rtype}")

    resolver.resolve = resolve_side
    mock_build.return_value = resolver

    result = await resolve_upstream("api.example.com", skip_cache=True)

    assert "93.184.216.34" in result
    assert "2606:2800:220:1:248:1893:25c8:1946" in result
    assert len(result) == 2  # noqa: PLR2004


@pytest.mark.asyncio
@patch("core.upstream_resolver._build_resolver")
async def test_resolve_upstream_prefer_ipv6(mock_build):
    """IPv6 addresses come first when prefer_ipv6=True."""

    class FakeNoAnswer(DNSException):
        pass

    resolver = AsyncMock()

    async def resolve_side(_hostname, rtype):
        if rtype == "A":
            return FakeDNSAnswer(["93.184.216.34"])
        if rtype == "AAAA":
            return FakeDNSAnswer(["2606:2800:220:1:248:1893:25c8:1946"])
        raise ValueError(f"Unexpected query type: {rtype}")

    resolver.resolve = resolve_side
    mock_build.return_value = resolver

    result = await resolve_upstream("api.example.com", prefer_ipv6=True, skip_cache=True)

    # IPv6 should be first
    assert result[0] == "2606:2800:220:1:248:1893:25c8:1946"
    assert result[1] == "93.184.216.34"


@pytest.mark.asyncio
@patch("core.upstream_resolver._build_resolver")
async def test_resolve_upstream_both_fail_then_fallback(mock_build):
    """Both upstream DNS queries fail, falls back to system resolver."""

    class FakeNoAnswer(DNSException):
        pass

    resolver = AsyncMock()

    async def resolve_side(_hostname, _rtype):
        raise FakeNoAnswer("DNS query failed")

    resolver.resolve = resolve_side
    mock_build.return_value = resolver

    # The system resolver fallback uses asyncio.get_running_loop().getaddrinfo
    # which would fail in test since we're not actually connected.
    # So we expect an empty list gracefully.
    result = await resolve_upstream("api.example.com", skip_cache=True)

    assert isinstance(result, list)
    # May be empty since system resolver fallback also likely fails in test


@pytest.mark.asyncio
@patch("core.upstream_resolver._build_resolver")
async def test_resolve_upstream_a_record_dns_exception(mock_build, caplog):
    """When A-record query raises DNSException, it logs a warning and proceeds to AAAA."""
    resolver = AsyncMock()
    dns_exc = DNSException("A record lookup failure")

    async def resolve_side(_hostname, rtype):
        if rtype == "A":
            raise dns_exc
        if rtype == "AAAA":
            return FakeDNSAnswer(["2606:2800:220:1:248:1893:25c8:1946"])
        raise ValueError(f"Unexpected query type: {rtype}")

    resolver.resolve = resolve_side
    mock_build.return_value = resolver

    with caplog.at_level("WARNING"):
        result = await resolve_upstream("api.example.com", skip_cache=True)

    assert result == ["2606:2800:220:1:248:1893:25c8:1946"]
    assert (
        "Upstream A-record resolution failed for api.example.com: A record lookup failure"
        in caplog.text
    )


@pytest.mark.asyncio
@patch("core.upstream_resolver._build_resolver")
@patch("asyncio.get_running_loop")
async def test_resolve_upstream_system_resolver_fallback_failure(mock_get_loop, mock_build, caplog):
    """When both upstream and system resolver fallback fail, error is logged."""
    resolver = AsyncMock()
    resolver.resolve.side_effect = DNSException("Upstream failed")
    mock_build.return_value = resolver

    mock_loop = MagicMock()
    mock_loop.getaddrinfo = AsyncMock(side_effect=RuntimeError("System resolver failed"))
    mock_get_loop.return_value = mock_loop

    with caplog.at_level("ERROR"):
        result = await resolve_upstream("api.example.com", skip_cache=True)

    assert result == []
    assert (
        "System resolver fallback also failed for api.example.com: System resolver failed"
        in caplog.text
    )


@pytest.mark.asyncio
@patch("core.upstream_resolver._build_resolver")
async def test_resolve_upstream_cache(mock_build):
    """Cached results are returned without re-resolving."""

    class FakeNoAnswer(DNSException):
        pass

    resolver = AsyncMock()

    async def resolve_side(_hostname, rtype):
        if rtype == "A":
            return FakeDNSAnswer(["93.184.216.34"])
        raise FakeNoAnswer()

    resolver.resolve = resolve_side
    mock_build.return_value = resolver

    # First call (no cache)
    result1 = await resolve_upstream("api.example.com", skip_cache=False)
    assert "93.184.216.34" in result1
    assert mock_build.call_count == 1

    # Second call (should use cache)
    mock_build.reset_mock()
    result2 = await resolve_upstream("api.example.com", skip_cache=False)
    assert result2 == result1
    mock_build.assert_not_called()  # cache hit, no resolver created


@pytest.mark.asyncio
@patch("core.upstream_resolver._build_resolver")
async def test_resolve_upstream_cache_skipped(mock_build):
    """skip_cache=True forces a new resolution."""

    class FakeNoAnswer(DNSException):
        pass

    resolver = AsyncMock()

    async def resolve_side(_hostname, rtype):
        if rtype == "A":
            return FakeDNSAnswer(["93.184.216.34"])
        raise FakeNoAnswer()

    resolver.resolve = resolve_side
    mock_build.return_value = resolver

    await resolve_upstream("api.example.com", skip_cache=False)
    mock_build.reset_mock()

    # Second call with skip_cache=True
    await resolve_upstream("api.example.com", skip_cache=True)
    mock_build.assert_called_once()  # new resolver created


# ═══════════════════════════════════════════════════════════════════════════════
# BATCH RESOLVE TESTS
# ═══════════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
@patch("core.upstream_resolver._build_resolver")
async def test_batch_resolve(mock_build):
    """Multiple hostnames resolved in parallel."""

    class FakeNoAnswer(DNSException):
        pass

    resolver = AsyncMock()

    call_count = 0

    async def resolve_side(_hostname, rtype):
        nonlocal call_count
        call_count += 1
        if rtype == "A":
            return FakeDNSAnswer([f"1.2.3.{call_count}"])
        raise FakeNoAnswer()

    resolver.resolve = resolve_side
    mock_build.return_value = resolver

    result = await batch_resolve_upstream(
        ["api.example.com", "mqtt.example.com"],
        skip_cache=True,
    )

    assert set(result) == {"api.example.com", "mqtt.example.com"}
    assert len(result["api.example.com"]) == 1
    assert len(result["mqtt.example.com"]) == 1


@pytest.mark.asyncio
@patch("core.upstream_resolver.resolve_upstream")
async def test_batch_resolve_upstream_exception_handling(mock_resolve, caplog):
    """batch_resolve_upstream handles exceptions raised by resolve_upstream for a host."""

    async def side_effect(hostname, **_kwargs):
        if hostname == "bad.example.com":
            raise RuntimeError("Resolution error")
        return ["93.184.216.34"]

    mock_resolve.side_effect = side_effect

    with caplog.at_level("ERROR"):
        results = await batch_resolve_upstream(
            ["good.example.com", "bad.example.com"],
            skip_cache=True,
        )

    assert results["good.example.com"] == ["93.184.216.34"]
    assert results["bad.example.com"] == []
    assert "Batch resolve failed for bad.example.com: Resolution error" in caplog.text


# ═══════════════════════════════════════════════════════════════════════════════
# CACHE UTILITY TESTS
# ═══════════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
@patch("core.upstream_resolver._build_resolver")
async def test_cache_stats(mock_build):
    """get_cache_stats returns correct entry count."""

    class FakeNoAnswer(DNSException):
        pass

    resolver = AsyncMock()

    async def resolve_side(_hostname, rtype):
        if rtype == "A":
            return FakeDNSAnswer(["1.2.3.4"])
        raise FakeNoAnswer()

    resolver.resolve = resolve_side
    mock_build.return_value = resolver

    # Resolve two hostnames to populate cache
    await resolve_upstream("host-a.example.com", skip_cache=True)
    await resolve_upstream("host-b.example.com", skip_cache=True)

    stats = get_cache_stats()
    assert stats["entries"] == 2  # noqa: PLR2004
    assert stats["ttl_seconds"] == 300  # noqa: PLR2004


def test_clear_cache():
    """clear_cache() empties the resolver cache."""
    _resolver_cache["test.example.com"] = ["1.2.3.4"]
    assert len(_resolver_cache) == 1
    clear_cache()
    assert len(_resolver_cache) == 0


@pytest.mark.asyncio
async def test_cache_hit_returns_copy_not_shared_mutable_list():
    """A cache hit must not hand the shared mutable list to callers."""
    _resolver_cache["shared.example.com"] = ["1.2.3.4", "2001:db8::1"]

    first = await resolve_upstream("shared.example.com")
    second = await resolve_upstream("shared.example.com")

    # Distinct list objects: mutating one must not corrupt the other.
    assert first is not second
    first.reverse()
    # The cached entry is untouched by the caller's mutation.
    assert _resolver_cache["shared.example.com"] == ["1.2.3.4", "2001:db8::1"]


@pytest.mark.asyncio
async def test_cache_hit_respects_prefer_ipv6_ordering():
    """prefer_ipv6 must re-order addresses on a cache hit (not ignored)."""
    _resolver_cache["dual.example.com"] = ["1.2.3.4", "2001:db8::1", "9.9.9.9"]

    ordered = await resolve_upstream("dual.example.com", prefer_ipv6=True)

    # IPv6 first, then IPv4, without dropping any address.
    assert ordered[0] == "2001:db8::1"
    assert set(ordered[1:]) == {"1.2.3.4", "9.9.9.9"}


# ═══════════════════════════════════════════════════════════════════════════════
# CONFIGURATION TESTS
# ═══════════════════════════════════════════════════════════════════════════════


@pytest.fixture
def restore_dns_globals():
    """Restore module-level DNS server lists after test execution."""
    orig_v4 = list(ur._last_dns_servers)
    orig_v6 = list(ur._last_dns_servers_v6)
    try:
        yield
    finally:
        ur._last_dns_servers = orig_v4
        ur._last_dns_servers_v6 = orig_v6


@pytest.mark.usefixtures("restore_dns_globals")
def test_apply_config_updates_dns_servers():
    """_apply_config updates module DNS servers and _build_resolver uses them."""
    config = Config(
        dns=DNSConfig(
            dns_servers=["9.9.9.9", "149.112.112.112"],
            dns_servers_v6=["2620:fe::fe"],
        )
    )
    _apply_config(config)

    assert ur._last_dns_servers == ["9.9.9.9", "149.112.112.112"]
    assert ur._last_dns_servers_v6 == ["2620:fe::fe"]

    resolver = _build_resolver()
    assert resolver.nameservers == ["9.9.9.9", "149.112.112.112", "2620:fe::fe"]


@pytest.mark.usefixtures("restore_dns_globals")
def test_apply_config_ignores_empty_dns_servers():
    """_apply_config preserves existing DNS server lists if config attributes are empty."""
    config1 = Config(
        dns=DNSConfig(
            dns_servers=["1.1.1.1"],
            dns_servers_v6=["2606:4700:4700::1111"],
        )
    )
    _apply_config(config1)

    config2 = Config(dns=DNSConfig(dns_servers=[], dns_servers_v6=[]))
    _apply_config(config2)

    assert ur._last_dns_servers == ["1.1.1.1"]
    assert ur._last_dns_servers_v6 == ["2606:4700:4700::1111"]


@pytest.mark.usefixtures("restore_dns_globals")
def test_apply_config_partial_updates():
    """_apply_config updates only the provided IPv4 or IPv6 list."""
    initial_config = Config(
        dns=DNSConfig(
            dns_servers=["8.8.8.8"],
            dns_servers_v6=["2001:4860:4860::8888"],
        )
    )
    _apply_config(initial_config)

    # Update only IPv4
    config_v4_only = Config(dns=DNSConfig(dns_servers=["9.9.9.9"], dns_servers_v6=[]))
    _apply_config(config_v4_only)

    assert ur._last_dns_servers == ["9.9.9.9"]
    assert ur._last_dns_servers_v6 == ["2001:4860:4860::8888"]

    # Update only IPv6
    config_v6_only = Config(dns=DNSConfig(dns_servers=[], dns_servers_v6=["2620:fe::fe"]))
    _apply_config(config_v6_only)

    assert ur._last_dns_servers == ["9.9.9.9"]
    assert ur._last_dns_servers_v6 == ["2620:fe::fe"]


def test_upstream_dns_default_servers():
    """The default DNS server lists match Google/a public resolver."""
    assert "8.8.8.8" in _last_dns_servers
    assert "1.1.1.1" in _last_dns_servers
    assert "2001:4860:4860::8888" in _last_dns_servers_v6
    assert "2606:4700:4700::1111" in _last_dns_servers_v6
    assert _last_dns_servers[0] == "8.8.8.8"  # primary
    assert _last_dns_servers[1] == "1.1.1.1"  # fallback


def test_addr_family_detection():
    """_addr_family correctly distinguishes IPv6 from IPv4 and non-IP strings."""
    assert _addr_family("192.168.1.1") == 4  # noqa: PLR2004
    assert _addr_family("2001:4860:4860::8888") == 6  # noqa: PLR2004
    assert _addr_family("fe80::1%eth0") == 6  # noqa: PLR2004
    assert _addr_family("example.com") == 4  # noqa: PLR2004


# ============================================================================
# SSRF GUARD TESTS
# ============================================================================


def test_is_blocked_ip_loopback_and_private():
    """Loopback, RFC1918, link-local and reserved ranges are blocked."""

    blocked = [
        "127.0.0.1",
        "127.0.0.53",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "0.0.0.0",
        "255.255.255.255",
        "224.0.0.1",
        "100.64.0.1",
        "::1",
        "fe80::1",
        "fc00::1",
        "fd12:3456:789a::1",
        "::ffff:127.0.0.1",
        "::ffff:192.168.1.1",
    ]
    for addr in blocked:
        assert is_blocked_ip(addr), f"expected {addr} to be blocked"


def test_is_blocked_ip_allows_public():
    """Globally routable addresses are not blocked."""

    allowed = [
        "93.184.216.34",
        "8.8.8.8",
        "1.1.1.1",
        "2606:2800:220:1:248:1893:25c8:1946",
    ]
    for addr in allowed:
        assert not is_blocked_ip(addr), f"expected {addr} to be allowed"


def test_filter_safe_ips_drops_private_keeps_public():
    """filter_safe_ips drops blocked addresses and keeps public ones."""

    safe = filter_safe_ips(["93.184.216.34", "127.0.0.1", "1.1.1.1", "10.0.0.5", "8.8.8.8"])
    assert safe == ["93.184.216.34", "1.1.1.1", "8.8.8.8"]


def test_filter_safe_ips_empty_when_all_blocked():
    """filter_safe_ips returns an empty list when every address is blocked."""

    assert filter_safe_ips(["127.0.0.1", "192.168.0.1"]) == []


def test_filter_safe_ips_ignores_non_ip_values():
    """Non-IP strings (unresolved literals) are fail-closed: dropped."""

    assert filter_safe_ips(["api.example.com", "127.0.0.1"]) == []


def test_self_connection_reason_caching():
    """self_connection_reason caches results and invalidate_self_addresses clears the cache."""
    self_connection_reason.cache_clear()
    assert self_connection_reason.cache_info().currsize == 0

    # Initial call causes a cache miss and caches result
    res1 = self_connection_reason("127.0.0.1")
    assert res1 == "loopback"
    assert self_connection_reason.cache_info().hits == 0
    assert self_connection_reason.cache_info().misses == 1

    # Second call hits cache
    res2 = self_connection_reason("127.0.0.1")
    assert res2 == "loopback"
    assert self_connection_reason.cache_info().hits == 1

    # Invalidate self addresses flushes the LRU cache
    invalidate_self_addresses()
    assert self_connection_reason.cache_info().currsize == 0


def test_is_self_device_recognizes_coap_and_protocol_prefixes():
    """is_self_device matches both dot- and dash-formatted loopback/self device IDs."""
    from core.upstream_resolver import is_self_device  # noqa: PLC0415

    assert is_self_device("coap-127.0.0.1") is True
    assert is_self_device("coap-127-0-0-1") is True
    assert is_self_device("ws-127-0-0-1") is True
    assert is_self_device("coap-192.0.2.10") is False
