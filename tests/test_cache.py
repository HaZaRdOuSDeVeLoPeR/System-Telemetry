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

    def test_batch_coalesces_multiple_updates_to_one_atomic_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = CacheManager(Path(tmp))
            writes = []
            original_write_now = cache._write_now

            def count_write(device, document):
                writes.append(device)
                original_write_now(device, document)

            cache._write_now = count_write
            with cache.batch():
                cache.publish("cpu", {"cpu.temperature_c": Metric(55.0, "°C", "hwmon")})
                cache.publish_job_status("cpu", "temperature", "success")
                cache.publish_job_status("cpu", "usage", "running")
                self.assertEqual(writes, [])

            self.assertEqual(writes, ["cpu"])
            data = json.loads((Path(tmp) / "cpu-telemetry.json").read_text())
            self.assertEqual(data["metrics"]["cpu.temperature_c"]["value"], 55.0)
            self.assertEqual(data["jobs"]["temperature"]["status"], "success")
            self.assertEqual(data["jobs"]["usage"]["status"], "running")

    def test_batch_flushes_each_device_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = CacheManager(Path(tmp))
            writes = []
            original_write_now = cache._write_now

            def count_write(device, document):
                writes.append(device)
                original_write_now(device, document)

            cache._write_now = count_write
            with cache.batch():
                cache.publish("cpu", {"cpu.temperature_c": Metric(55.0, "°C")})
                cache.publish("memory", {"memory.ram.total_bytes": Metric(1024, "B")})
                cache.publish_job_status("cpu", "temperature", "success")
                cache.publish_job_status("memory", "usage", "success")

            self.assertEqual(writes, ["cpu", "memory"])

    def test_rejects_cross_device_metric(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                CacheManager(Path(tmp)).publish("cpu", {"gpu.temperature_c": Metric(1, "°C")})

if __name__ == "__main__": unittest.main()
