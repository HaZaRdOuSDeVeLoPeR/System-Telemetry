from __future__ import annotations

import threading
import time
from collections.abc import Callable, Hashable, Iterable
from pathlib import Path


class PathDiscoveryCache:
    """Cache discovered sysfs paths while detecting removal and periodic hotplug.

    Cached paths are reused for ``ttl_seconds``. If any cached path disappears,
    discovery is refreshed immediately. Empty results are cached for the same
    TTL so unavailable devices do not cause a directory scan on every run.
    """

    def __init__(self, ttl_seconds: float = 30.0):
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self.ttl_seconds = ttl_seconds
        self._entries: dict[Hashable, tuple[float, tuple[Path, ...]]] = {}
        self._lock = threading.RLock()

    def get(self, key: Hashable, discover: Callable[[], Iterable[Path]]) -> list[Path]:
        with self._lock:
            now = time.monotonic()
            cached = self._entries.get(key)
            if cached is not None:
                expires_at, paths = cached
                if now < expires_at and all(path.exists() for path in paths):
                    return list(paths)

            paths = tuple(discover())
            self._entries[key] = (now + self.ttl_seconds, paths)
            return list(paths)

    def invalidate(self, key: Hashable) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
