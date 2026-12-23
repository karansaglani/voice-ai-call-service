"""Thread-safe in-memory CallStateStore with TTL reaping of stale calls.

Drop-in replacement for production: implement the same `CallStateStore` protocol
backed by Redis/Valkey (`SET key 1 NX EX ttl` + atomic capacity Lua script) to
share concurrency limits across horizontally scaled pods.
"""

import threading
import time
from typing import Callable, Dict, Tuple


class InMemoryCallStore:
    """Thread-safe slot tracker with monotonic-clock TTL expiry."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._slots: Dict[str, float] = {}  # call_id -> expires_at
        self._total_accepted = 0
        self._total_rejected = 0

    def _reap_expired_locked(self, now: float) -> None:
        expired = [cid for cid, exp in self._slots.items() if exp <= now]
        for cid in expired:
            del self._slots[cid]

    def try_acquire(self, call_id: str, max_concurrent: int, ttl_secs: float) -> Tuple[bool, str]:
        with self._lock:
            now = self._clock()
            self._reap_expired_locked(now)
            if call_id in self._slots:
                self._slots[call_id] = now + ttl_secs
                return True, "idempotent_existing"
            if len(self._slots) >= max_concurrent:
                self._total_rejected += 1
                return False, "at_capacity"
            self._slots[call_id] = now + ttl_secs
            self._total_accepted += 1
            return True, "admitted"

    def record_rejection(self) -> None:
        with self._lock:
            self._total_rejected += 1

    def release(self, call_id: str) -> None:
        with self._lock:
            self._slots.pop(call_id, None)

    def active_count(self) -> int:
        with self._lock:
            self._reap_expired_locked(self._clock())
            return len(self._slots)

    def stats(self) -> Tuple[int, int, int]:
        with self._lock:
            self._reap_expired_locked(self._clock())
            return len(self._slots), self._total_accepted, self._total_rejected
