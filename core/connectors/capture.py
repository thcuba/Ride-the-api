"""Bridge genuine connector exchanges into the learning orchestrator.

Connectors talk to robots on their own network threads; the orchestrator lives on the
application event loop. The bridge keeps those worlds apart with a bounded queue and one
worker, so a slow database or language model never blocks a robot command, and a full
queue drops an exchange instead of growing without limit. Accepted exchanges are drained
before shutdown closes the database.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import queue
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.connectors.base import ConnectorExchange

if TYPE_CHECKING:
    from core.pipeline.orchestrator import LearningOrchestrator

logger = logging.getLogger(__name__)

_SENTINEL = object()
_DEFAULT_MAX_QUEUE = 256
_WAIT_TIMEOUT_SECONDS = 30.0


def reply_result_code(reply: Any) -> int | None:
    """Return the numeric verdict in a reply, ignoring booleans and missing verdicts."""
    if not isinstance(reply, dict):
        return None
    data = reply.get("data")
    inner = data if isinstance(data, dict) else reply
    result = inner.get("result")
    if isinstance(result, dict):
        code = result.get("code")
        return code if isinstance(code, int) and not isinstance(code, bool) else None
    if isinstance(result, list):
        for item in result:
            code = item.get("code") if isinstance(item, dict) else None
            if isinstance(code, int) and not isinstance(code, bool):
                return code
    return None


@dataclass(frozen=True)
class CaptureRequest:
    """Immutable metadata for one correlation slot, valid until publish confirmation."""

    device_id: str
    reply_topic: str
    request_id: Any
    method: str
    request: dict[str, Any]
    protocol: str
    connector: str
    name: str = ""
    model: str = ""
    vendor: str = "unknown"


@dataclass
class _CaptureCandidate:
    owner: Any
    details: CaptureRequest
    armed: bool = False
    started: float = 0.0
    reply: dict[str, Any] | None = None


def _id_key(value: Any) -> tuple[str, Any]:
    return (type(value).__name__, value)


class ExchangeTracker:
    """Correlate genuinely published requests with replies from the device's reply topic.

    One tracker can be shared by producers that observe the same device. A candidate only
    becomes eligible once the producer confirms the broker accepted the publish; a reply
    delivered synchronously inside ``publish`` is held until that confirmation. Each candidate
    answers at most once, and expired or detached candidates are discarded. Identical reply
    deliveries observed by overlapping producers for the same device and request id are
    counted once; genuinely different replies remain separate.
    """

    def __init__(
        self,
        recorder: Any = None,
        *,
        ttl: float = 60.0,
        max_pending: int = 128,
        duplicate_window: float = 2.0,
        clock: Any = None,
    ) -> None:
        self._lock = threading.Lock()
        self._recorder: Any = recorder
        self._ttl = max(0.0, ttl)
        self._max_pending = max(1, max_pending)
        self._duplicate_window = max(0.0, duplicate_window)
        self._clock = clock or time.monotonic
        self._pending: OrderedDict[int, _CaptureCandidate] = OrderedDict()
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._next_token = 0

    def set_recorder(self, recorder: Any) -> None:
        """Change the sink for future captures; clearing it also rejects in-flight delivery."""
        with self._lock:
            self._recorder = recorder if callable(recorder) else None
            if self._recorder is None:
                self._pending.clear()
                self._seen.clear()

    def clear(self, owner: Any = None) -> None:
        with self._lock:
            if owner is None:
                self._pending.clear()
                self._seen.clear()
                return
            for token in [t for t, c in self._pending.items() if c.owner is owner]:
                self._pending.pop(token, None)

    def reserve(self, owner: Any, details: CaptureRequest) -> int | None:
        """Reserve a correlation slot before publishing. The slot is not armed yet."""
        if not isinstance(details.request, dict):
            return None
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            if self._recorder is None:
                return None
            while len(self._pending) >= self._max_pending:
                self._pending.popitem(last=False)
            self._next_token += 1
            token = self._next_token
            self._pending[token] = _CaptureCandidate(
                owner=owner,
                details=CaptureRequest(
                    device_id=details.device_id,
                    reply_topic=details.reply_topic,
                    request_id=details.request_id,
                    method=details.method,
                    request=copy.deepcopy(details.request),
                    protocol=details.protocol,
                    connector=details.connector,
                    name=details.name,
                    model=details.model,
                    vendor=details.vendor,
                ),
                started=now,
            )
            return token

    def cancel(self, token: int | None) -> None:
        if token is None:
            return
        with self._lock:
            self._pending.pop(token, None)

    def confirm(self, token: int | None, *, started: float | None = None) -> None:
        """Mark a publish as accepted and capture a reply already delivered synchronously."""
        if token is None:
            return
        exchange: ConnectorExchange | None = None
        now = self._clock()
        with self._lock:
            candidate = self._pending.get(token)
            if candidate is None:
                return
            candidate.armed = True
            candidate.started = started if started is not None else now
            if candidate.reply is not None:
                exchange = self._claim_locked(token, candidate, now)
        if exchange is not None:
            self._deliver(exchange)

    def resolve(self, owner: Any, *, reply_topic: str, request_id: Any, reply: Any) -> None:
        """Deliver a message received from the device's reply topic, if it answers this owner."""
        if not isinstance(reply, dict) or not isinstance(reply_topic, str):
            return
        now = self._clock()
        exchange: ConnectorExchange | None = None
        with self._lock:
            self._prune_locked(now)
            wanted = _id_key(request_id)
            for token, candidate in self._pending.items():
                details = candidate.details
                if (
                    candidate.owner is not owner
                    or details.reply_topic != reply_topic
                    or candidate.reply is not None
                ):
                    continue
                if _id_key(details.request_id) == wanted:
                    snapshot = copy.deepcopy(reply)
                    if candidate.armed:
                        candidate.reply = snapshot
                        exchange = self._claim_locked(token, candidate, now)
                    else:
                        # The broker callback ran inside publish: wait for confirmation.
                        candidate.reply = snapshot
                    break
        if exchange is not None:
            self._deliver(exchange)

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self._ttl
        # An unarmed candidate is measured from its reservation, an armed one from its publish.
        for token in [t for t, c in self._pending.items() if c.started <= cutoff]:
            self._pending.pop(token, None)
        seen_cutoff = now - self._duplicate_window
        for key in [k for k, ts in self._seen.items() if ts < seen_cutoff]:
            self._seen.pop(key, None)

    def _fingerprint(self, candidate: _CaptureCandidate, reply: dict[str, Any]) -> str | None:
        details = candidate.details
        try:
            encoded = json.dumps(
                [details.device_id, details.reply_topic, _id_key(details.request_id), reply],
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")
        except (TypeError, ValueError):
            return None
        return hashlib.sha256(encoded).hexdigest()

    def _claim_locked(
        self, token: int, candidate: _CaptureCandidate, now: float
    ) -> ConnectorExchange | None:
        reply = candidate.reply
        if reply is None:
            return None
        self._pending.pop(token, None)
        fingerprint = self._fingerprint(candidate, reply)
        if fingerprint is not None:
            seen_at = self._seen.get(fingerprint)
            if seen_at is not None and now - seen_at <= self._duplicate_window:
                return None
            self._seen[fingerprint] = now
            while len(self._seen) > self._max_pending:
                self._seen.popitem(last=False)
        details = candidate.details
        latency_ms = max(0.0, (now - candidate.started) * 1000.0)
        return ConnectorExchange(
            device_id=details.device_id,
            vendor=details.vendor,
            protocol=details.protocol,
            method=details.method,
            request=copy.deepcopy(details.request),
            response=copy.deepcopy(reply),
            latency_ms=latency_ms,
            connector=details.connector,
            name=details.name,
            model=details.model,
            response_code=reply_result_code(reply),
        )

    def _deliver(self, exchange: ConnectorExchange) -> None:
        # Holding the lock across the handoff makes detach a real boundary: the recorder is
        # non-blocking (the bridge only enqueues), and no delivery can land after detach returns.
        with self._lock:
            recorder = self._recorder
            if recorder is None:
                return
            try:
                recorder(exchange)
            except Exception:  # noqa: BLE001 - learning capture must never break a command
                logger.warning("Exchange capture failed for %s", exchange.device_id)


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
