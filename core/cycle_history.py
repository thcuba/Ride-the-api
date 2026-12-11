"""What a device did, kept where a restart cannot lose it.

A device that runs a job — a robot that cleans, a washer that washes — produces a fact at the
end of every job: it started at this time, it ran this program, it ended this way, it used this
much energy. That fact is not state: the state says "idle" both before and after, so a consumer
that only reads state can never tell that anything happened.

The rule this store follows comes from ``JustAnotherPU/hisense-local-ha``
(``hisense_local/cycles.py``): **a file that cannot be read is never overwritten**. A corrupt
history is a bug to be looked at, not a reason to silently start from zero — so the store keeps
working in memory, says so, and leaves the file alone until it can be written safely again.

Writes are atomic (``.tmp`` + ``replace``), the same shape ``core/device_catalog`` uses, so a
crash mid-write cannot leave a half-written history behind.

Adapted from ``JustAnotherPU/hisense-local-ha``. See THIRD_PARTY_NOTICES.md.

Original work: Copyright (c) JustAnotherPU -- MIT License.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger(__name__)

# How many cycles are worth keeping. Enough to answer "what did it do this week" without
# turning a device's history into an unbounded file.
DEFAULT_MAX_RECORDS = 500


@dataclass
class CycleRecord:
    """One finished job, as the device reported it."""

    device_id: str
    started_at: float = 0.0
    finished_at: float = field(default_factory=time.time)
    program: str = ""
    outcome: str = ""
    energy: float | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def duration(self) -> float:
        """Seconds the job took, or 0 when the start was never seen."""
        if not self.started_at:
            return 0.0
        return max(0.0, self.finished_at - self.started_at)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["duration"] = self.duration
        return payload


class CycleStore:
    """A bounded, atomic, per-device history of finished cycles.

    ``path`` is where the history lives. When it cannot be read the store keeps the records in
    memory and reports ``degraded`` — it never truncates or replaces the file it could not
    understand.
    """

    def __init__(self, path: Path | None = None, max_records: int = DEFAULT_MAX_RECORDS) -> None:
        self._path = path
        self._max = max(1, int(max_records))
        self._lock = threading.RLock()
        self._records: list[CycleRecord] = []
        self._degraded = False
        self._load()

    # ── write ────────────────────────────────────────────────────────────────────────────

    def record(self, record: CycleRecord) -> CycleRecord:
        """Append one finished cycle, trimming the oldest beyond ``max_records``."""
        with self._lock:
            self._records.append(record)
            del self._records[: -self._max]
            self._persist()
        logger.info(
            "Cycle history: %s finished %s (%s, %.0fs)",
            record.device_id,
            record.program or "cycle",
            record.outcome or "unknown",
            record.duration,
        )
        return record

    def clear(self, device_id: str | None = None) -> int:
        """Drop the history of one device, or all of it. Returns how many records went."""
        with self._lock:
            before = len(self._records)
            if device_id is None:
                self._records.clear()
            else:
                self._records = [item for item in self._records if item.device_id != device_id]
            removed = before - len(self._records)
            if removed:
                self._persist()
            return removed

    # ── read ─────────────────────────────────────────────────────────────────────────────

    def cycles(self, device_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """The most recent cycles, newest last, optionally for one device."""
        with self._lock:
            selected = [
                item for item in self._records if device_id is None or item.device_id == device_id
            ]
        return [item.to_dict() for item in selected[-limit:]]

    def count(self, device_id: str | None = None) -> int:
        with self._lock:
            if device_id is None:
                return len(self._records)
            return sum(1 for item in self._records if item.device_id == device_id)

    @property
    def degraded(self) -> bool:
        """True when the file could not be read and the history lives only in memory."""
        return self._degraded

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "path": str(self._path) if self._path is not None else None,
                "records": len(self._records),
                "max_records": self._max,
                "degraded": self._degraded,
            }

    # ── persistence ──────────────────────────────────────────────────────────────────────

    def _persist(self) -> None:
        """Write atomically. A failure is logged and the in-memory history stays usable."""
        if self._path is None or self._degraded:
            # ``degraded`` means the file holds something we could not read: writing now would
            # destroy it. The history keeps working in memory instead.
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temp = self._path.with_suffix(".tmp")
            temp.write_text(
                json.dumps([asdict(item) for item in self._records], indent=2),
                encoding="utf-8",
            )
            temp.replace(self._path)
        except Exception as exc:  # noqa: BLE001 - history is a convenience, not a lifeline
            logger.warning("Cycle history: could not persist to %s: %s", self._path, exc)

    def _load(self) -> None:
        if self._path is None or not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 - a corrupt file is reported, never wiped
            self._degraded = True
            logger.warning(
                "Cycle history: %s is unreadable (%s); keeping history in memory and leaving "
                "the file untouched",
                self._path,
                exc,
            )
            return
        if not isinstance(raw, list):
            self._degraded = True
            logger.warning(
                "Cycle history: %s does not contain a list; keeping history in memory",
                self._path,
            )
            return
        for entry in raw:
            if not isinstance(entry, dict) or not entry.get("device_id"):
                continue
            try:
                self._records.append(
                    CycleRecord(
                        device_id=str(entry["device_id"]),
                        started_at=float(entry.get("started_at") or 0.0),
                        finished_at=float(entry.get("finished_at") or 0.0),
                        program=str(entry.get("program") or ""),
                        outcome=str(entry.get("outcome") or ""),
                        energy=_as_float(entry.get("energy")),
                        detail=_as_detail(entry.get("detail")),
                    )
                )
            except (TypeError, ValueError):
                logger.debug("Cycle history: skipping malformed record %r", entry)
        del self._records[: -self._max]


def _as_float(value: Any) -> float | None:  # noqa: ANN401 - whatever the file held
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_detail(value: Any) -> dict[str, Any]:  # noqa: ANN401 - whatever the file held
    return dict(value) if isinstance(value, dict) else {}


_store: CycleStore | None = None


def get_cycle_store() -> CycleStore:
    """The process-wide history. Configured once at startup, like the catalog."""
    global _store  # noqa: PLW0603 - a single lazily built process-wide store
    if _store is None:
        _store = CycleStore()
    return _store


def configure_cycle_store(path: Path | None, max_records: int = DEFAULT_MAX_RECORDS) -> CycleStore:
    """Point the process history at a file so it survives a restart."""
    global _store  # noqa: PLW0603
    _store = CycleStore(path, max_records=max_records)
    return _store
