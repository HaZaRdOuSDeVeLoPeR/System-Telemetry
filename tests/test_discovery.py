import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.discovery import PathDiscoveryCache


class PathDiscoveryCacheTests(unittest.TestCase):
    def test_reuses_paths_until_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = root / "first"
            first.touch()
            calls = []
            cache = PathDiscoveryCache(ttl_seconds=30)

            def discover():
                calls.append(1)
                return [first]

            with patch("core.discovery.time.monotonic", side_effect=[0.0, 1.0, 31.0]):
                self.assertEqual(cache.get("devices", discover), [first])
                self.assertEqual(cache.get("devices", discover), [first])
                self.assertEqual(cache.get("devices", discover), [first])

            self.assertEqual(len(calls), 2)

    def test_missing_cached_path_forces_immediate_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = root / "first"
            second = root / "second"
            first.touch()
            calls = []
            cache = PathDiscoveryCache(ttl_seconds=30)

            def discover():
                calls.append(1)
                return [first] if first.exists() else [second] if second.exists() else []

            self.assertEqual(cache.get("devices", discover), [first])
            first.unlink()
            second.touch()
            self.assertEqual(cache.get("devices", discover), [second])
            self.assertEqual(len(calls), 2)

    def test_empty_results_are_cached_until_expiry(self):
        cache = PathDiscoveryCache(ttl_seconds=30)
        calls = []
        with patch("core.discovery.time.monotonic", side_effect=[0.0, 1.0, 31.0]):
            self.assertEqual(cache.get("missing", lambda: calls.append(1) or []), [])
            self.assertEqual(cache.get("missing", lambda: calls.append(1) or []), [])
            self.assertEqual(cache.get("missing", lambda: calls.append(1) or []), [])
        self.assertEqual(len(calls), 2)

    def test_nested_discovery_uses_reentrant_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "device"
            path.touch()
            cache = PathDiscoveryCache()
            self.assertEqual(
                cache.get("outer", lambda: cache.get("inner", lambda: [path])),
                [path],
            )

    def test_rejects_nonpositive_ttl(self):
        with self.assertRaises(ValueError):
            PathDiscoveryCache(ttl_seconds=0)


if __name__ == "__main__":
    unittest.main()
