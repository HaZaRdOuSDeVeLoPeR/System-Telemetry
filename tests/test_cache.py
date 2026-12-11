import json
import tempfile
import unittest
from pathlib import Path
from core.cache import CacheManager
from core.models import Metric

class CacheTests(unittest.TestCase):
    def test_atomic_per_device_publish_and_last_good_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = CacheManager(Path(tmp))
            cache.publish("cpu", {"cpu.temperature_c": Metric(55.0, "°C", "hwmon")})
            cache.publish_failure("cpu", ["cpu.temperature_c"], "read failed")
            path = Path(tmp) / "cpu-telemetry.json"
            data = json.loads(path.read_text())
            record = data["metrics"]["cpu.temperature_c"]
            self.assertEqual(record["value"], 55.0)
            self.assertEqual(record["status"], "error")
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])
            self.assertEqual(list(Path(tmp).glob(".*.tmp")), [])

    def test_rejects_cross_device_metric(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                CacheManager(Path(tmp)).publish("cpu", {"gpu.temperature_c": Metric(1, "°C")})

if __name__ == "__main__": unittest.main()
