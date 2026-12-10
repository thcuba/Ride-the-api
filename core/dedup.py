"""Short-lived cache of recently seen request ids, so a retry is not a second command.

Devices and vendor clouds retry. A retry that reaches a handler twice does not
"try again" — it applies the same change twice, and for a command like *dock* or
*start* the second application is not harmless. The fix is not to make handlers
idempotent one at a time; it is to notice, once, that this id has already been
answered and hand back the answer that was already produced.

The window is deliberately short: a request id is only meaningful for as long as a
sender might still be retrying it, and keeping it longer turns a reused id into a
wrong answer. Entries are keyed by ``(scope, request_id)`` so two devices that
happen to use the same counter cannot collide.

Adapted from the duplicate-request cache in ``JustAnotherPU/mova-local-ha``
(``mova_local/guard.py``), reduced to the vendor-neutral part: the cache itself.
See THIRD_PARTY_NOTICES.md.

Original work: Copyright (c) JustAnotherPU -- MIT License.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

DEFAULT_TTL_SECONDS = 60.0
DEFAULT_MAX_ENTRIES = 4096


@dataclass
class _Entry:
    value: Any
    expires_at: float


@dataclass
class DedupCache:
    """TTL cache keyed by ``(scope, request_id)``.

    ``clock`` is injectable so a test does not have to sleep to cross the TTL.
    """

    ttl: float = DEFAULT_TTL_SECONDS
    max_entries: int = DEFAULT_MAX_ENTRIES
    clock: Callable[[], float] = time.monotonic
    _entries: dict[tuple[str, str], _Entry] = field(default_factory=dict)

    def _key(self, scope: str, request_id: Any) -> tuple[str, str]:  # noqa: ANN401
        return (scope, str(request_id))

    def _purge(self, now: float) -> None:
        for key in [key for key, entry in self._entries.items() if entry.expires_at <= now]:
            del self._entries[key]

    def get(self, scope: str, request_id: Any) -> Any | None:  # noqa: ANN401
        """The answer already produced for this id, or ``None`` if absent or expired."""
        key = self._key(scope, request_id)
        entry = self._entries.get(key)
        if entry is None:
            return None
        if entry.expires_at <= self.clock():
            del self._entries[key]
            return None
        return entry.value

    def put(self, scope: str, request_id: Any, value: Any) -> None:  # noqa: ANN401
        """Remember an id and the answer it produced."""
        now = self.clock()
        if len(self._entries) >= self.max_entries:
            self._purge(now)
            if len(self._entries) >= self.max_entries:
                # Still full of live entries: drop the one closest to expiry, because it is
                # the least likely to still be retried.
                oldest = min(self._entries, key=lambda key: self._entries[key].expires_at)
                del self._entries[oldest]
        self._entries[self._key(scope, request_id)] = _Entry(value=value, expires_at=now + self.ttl)

    def seen(self, scope: str, request_id: Any) -> bool:  # noqa: ANN401
        """Whether this id is still inside its window."""
        return self.get(scope, request_id) is not None

    def forget(self, scope: str, request_id: Any) -> None:  # noqa: ANN401
        self._entries.pop(self._key(scope, request_id), None)

    def clear(self) -> None:
        self._entries.clear()

    def __len__(self) -> int:
        return len(self._entries)


_dedup_cache: DedupCache | None = None


def get_dedup_cache() -> DedupCache:
    """The process-wide cache."""
    global _dedup_cache  # noqa: PLW0603 - a single lazily built process-wide cache
    if _dedup_cache is None:
        _dedup_cache = DedupCache()
    return _dedup_cache
