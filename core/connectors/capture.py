"""Bridge genuine connector exchanges into the learning orchestrator.

Connectors talk to robots on their own network threads; the orchestrator lives on the
application event loop. The bridge keeps those worlds apart with a bounded queue and one
worker, so a slow database or language model never blocks a robot command, and a full
queue drops an exchange instead of growing without limit. Accepted exchanges are drained
before shutdown closes the database.
"""

from __future__ import annotations

import asyncio
import logging
import queue
import threading
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from core.connectors.base import ConnectorExchange
    from core.pipeline.orchestrator import LearningOrchestrator

logger = logging.getLogger(__name__)

_SENTINEL = object()
_DEFAULT_MAX_QUEUE = 256
_WAIT_TIMEOUT_SECONDS = 30.0


class ConnectorCaptureBridge:
    """Feed successful connector exchanges to the orchestrator without blocking them."""

    def __init__(
        self,
        orchestrator: LearningOrchestrator,
        loop: asyncio.AbstractEventLoop,
        *,
        max_queue: int = _DEFAULT_MAX_QUEUE,
    ) -> None:
        self._orchestrator = orchestrator
        self._loop = loop
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=max(1, max_queue))
        self._lock = threading.Lock()
        self._closed = False
        self._dropped = 0
        self._accepted = 0
        self._captured = 0
        self._buffered = 0
        self._ignored = 0
        self._failed = 0
        self._busy_warning = False
        self._worker = threading.Thread(
            target=self._run,
            name="connector-capture",
            daemon=True,
        )
        self._worker.start()

    def submit(self, exchange: ConnectorExchange) -> bool:
        """Accept an exchange for capture. Never blocks; returns whether it was queued."""
        with self._lock:
            if self._closed:
                return False
            try:
                self._queue.put_nowait(exchange)
            except queue.Full:
                self._dropped += 1
                warn = not self._busy_warning
                self._busy_warning = True
            else:
                self._accepted += 1
                return True
        if warn:
            logger.warning("Connector capture queue is full; dropping exchanges")
        return False

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is _SENTINEL:
                    return
                self._capture(item)
            finally:
                self._queue.task_done()

    def _capture(self, exchange: ConnectorExchange) -> None:
        try:
            if self._loop.is_closed():
                raise RuntimeError("event loop is closed")  # noqa: TRY301
            future = asyncio.run_coroutine_threadsafe(
                self._orchestrator.capture_connector_exchange(exchange), self._loop
            )
            result = future.result(timeout=_WAIT_TIMEOUT_SECONDS)
        except Exception:  # noqa: BLE001 - one bad exchange must not stop the worker
            with self._lock:
                self._failed += 1
            logger.warning("Connector capture failed for %s", exchange.device_id)
            return
        action = result.get("action") if isinstance(result, dict) else None
        with self._lock:
            if action in {"buffered_for_learning", "learned_from_miss"}:
                self._captured += 1
                self._buffered += 1
            else:
                self._ignored += 1
            self._busy_warning = False

    async def wait_idle(self) -> None:
        """Wait until every accepted exchange has been handled."""
        await asyncio.to_thread(self._queue.join)

    async def aclose(self) -> None:
        """Stop accepting exchanges, finish those already accepted, then stop the worker."""
        with self._lock:
            first_close = not self._closed
            self._closed = True
        if first_close:
            while True:
                try:
                    self._queue.put_nowait(_SENTINEL)
                    break
                except queue.Full:
                    await asyncio.sleep(0.01)
        if self._worker.is_alive() and threading.current_thread() is not self._worker:
            await asyncio.to_thread(self._worker.join)

    def stats(self) -> dict[str, int]:
        """Sanitized counters, no payloads or credentials."""
        with self._lock:
            return {
                "queued": self._queue.qsize(),
                "accepted": self._accepted,
                "captured": self._captured,
                "buffered": self._buffered,
                "ignored": self._ignored,
                "failed": self._failed,
                "dropped": self._dropped,
            }
