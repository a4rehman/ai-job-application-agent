"""Small in-process rate limiter for login attempts and user-triggered runs.

It keeps state in memory, so limits reset on restart and are per API process.
That is enough to stop password guessing against a single small deployment;
put a shared store (e.g. Redis) behind it before running several replicas.
"""
import time
import threading
from typing import Dict, List


class SlidingWindowLimiter:
    def __init__(self) -> None:
        self._hits: Dict[str, List[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, key: str, window: float, now: float) -> List[float]:
        hits = [t for t in self._hits.get(key, []) if now - t < window]
        if hits:
            self._hits[key] = hits
        else:
            self._hits.pop(key, None)
        return hits

    def is_blocked(self, key: str, limit: int, window: float) -> bool:
        with self._lock:
            return len(self._prune(key, window, time.monotonic())) >= limit

    def hit(self, key: str, window: float) -> None:
        with self._lock:
            now = time.monotonic()
            self._prune(key, window, now)
            self._hits.setdefault(key, []).append(now)

    def seconds_until_free(self, key: str, window: float) -> int:
        with self._lock:
            hits = self._prune(key, window, time.monotonic())
            if not hits:
                return 0
            return max(0, int(window - (time.monotonic() - hits[0])) + 1)

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()


login_limiter = SlidingWindowLimiter()
run_limiter = SlidingWindowLimiter()
