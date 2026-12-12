import json
import tempfile
import unittest
from pathlib import Path

from core.cache import CacheManager
from core.models import Metric


class CacheTests(unittest.TestCase):
    def test_failure_marks_only_owned_metrics_stale_and_preserves_last_good_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = CacheManager(Path(tmp))
            cache.publish("cpu", {
                "cpu.temperature_c": Metric(55.0, "°C", "hwmon"),
                "cpu.usage_total": Metric(12.5, "%", "procfs"),
            }, collected_at=123.0, job="temperature")
            cache.publish("cpu", {
                "cpu.usage_total": Metric(20.0, "%", "procfs"),
            }, collected_at=124.0, job="usage")

            cache.publish_failure("cpu", "temperature")

            path = Path(tmp) / "cpu-telemetry.json"
            data = json.loads(path.read_text())
            temperature = data["metrics"]["cpu.temperature_c"]
            usage = data["metrics"]["cpu.usage_total"]
            self.assertEqual(temperature["value"], 55.0)
            self.assertEqual(temperature["collected_at"], 123.0)
            self.assertTrue(temperature["stale"])
            self.assertFalse(usage["stale"])
            self.assertNotIn("status", temperature)
            self.assertNotIn("error", temperature)
            self.assertNotIn("jobs", data)
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])
            self.assertEqual(list(Path(tmp).glob(".*.tmp")), [])

    def test_legacy_cache_is_migrated_to_stale_without_losing_last_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "cpu-telemetry.json").write_text(json.dumps({
                "schema_version": 1,
                "device": "cpu",
                "updated_at": 10.0,
                "metrics": {
                    "cpu.temperature_c": {
                        "value": 51.0, "unit": "°C", "source": "hwmon",
                        "collected_at": 9.0, "status": "ok", "error": None,
                    },
                },
                "jobs": {"temperature": {"status": "success"}},
            }))
            cache = CacheManager(root)
            cache.publish_failure("cpu", "temperature")
            data = json.loads((root / "cpu-telemetry.json").read_text())
            record = data["metrics"]["cpu.temperature_c"]
            self.assertEqual(record["value"], 51.0)
            self.assertEqual(record["collected_at"], 9.0)
            self.assertTrue(record["stale"])
            self.assertNotIn("status", record)
            self.assertNotIn("error", record)
            self.assertNotIn("jobs", data)

    def test_successful_publish_clears_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "cpu-telemetry.json").write_text(json.dumps({
                "schema_version": 1,
                "device": "cpu",
                "updated_at": 1.0,
                "metrics": {
                    "cpu.temperature_c": {
                        "value": 50.0, "unit": "°C", "source": "hwmon",
                        "collected_at": 1.0, "stale": True, "job": "temperature",
                    },
                },
                "jobs": {"temperature": {"status": "error"}},
            }))
            cache = CacheManager(root)
            cache.publish("cpu", {"cpu.temperature_c": Metric(56.0, "°C", "hwmon")}, job="temperature")
            data = json.loads((root / "cpu-telemetry.json").read_text())
            record = data["metrics"]["cpu.temperature_c"]
            self.assertEqual(record["value"], 56.0)
            self.assertFalse(record["stale"])
            self.assertEqual(record["job"], "temperature")
            self.assertNotIn("jobs", data)

    def test_retired_gpu_aggregate_metrics_are_removed_during_cache_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "gpu-telemetry.json").write_text(json.dumps({
                "schema_version": 1,
                "device": "gpu",
                "updated_at": 10.0,
                "metrics": {
                    "gpu.pcie": {"value": {"bus_id": "0000:01:00.0"}, "unit": "json", "source": "pci_sysfs", "collected_at": 9.0, "stale": False, "job": "identity"},
                    "gpu.sensor_status": {"value": {"nvapi_available": True}, "unit": "json", "source": "nvapi", "collected_at": 9.0, "stale": False, "job": "sensors"},
                    "gpu.pcie.bus_id": {"value": "0000:01:00.0", "unit": "text", "source": "pci_sysfs", "collected_at": 9.0, "stale": False, "job": "identity"},
                },
            }))
            cache = CacheManager(root)
            cache.publish("gpu", {"gpu.temperature_c": Metric(36, "°C", "nvml")}, job="telemetry")
            data = json.loads((root / "gpu-telemetry.json").read_text())
            self.assertNotIn("gpu.pcie", data["metrics"])
            self.assertNotIn("gpu.sensor_status", data["metrics"])
            self.assertIn("gpu.pcie.bus_id", data["metrics"])
            self.assertIn("gpu.temperature_c", data["metrics"])

    def test_development_metrics_are_grouped_with_full_property_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = CacheManager(Path(tmp))
            cache.publish("development", {
                "development.vscode.available": Metric(True, "bool", "PATH"),
                "development.vscode.version": Metric("1.150.0-1", "text", "package-manager"),
                "development.vscode.path": Metric("/usr/bin/code", "text", "PATH"),
            }, collected_at=123.0, job="inventory")

            data = json.loads((Path(tmp) / "development-telemetry.json").read_text())
            vscode = data["metrics"]["development.vscode"]
            self.assertEqual(set(vscode), {"available", "version", "path"})
            self.assertEqual(vscode["version"]["value"], "1.150.0-1")
            self.assertEqual(vscode["version"]["source"], "package-manager")
            self.assertEqual(vscode["version"]["collected_at"], 123.0)
            self.assertFalse(vscode["version"]["stale"])
            self.assertEqual(vscode["version"]["job"], "inventory")

    def test_development_snapshot_replaces_obsolete_properties(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = CacheManager(Path(tmp))
            cache.publish("development", {
                "development.vscode.available": Metric(True, "bool", "PATH"),
                "development.vscode.version": Metric(None, "text", "package-manager"),
                "development.vscode.error": Metric("old launcher failure", "text", "version-command"),
            }, job="inventory")
            cache.publish("development", {
                "development.vscode.available": Metric(True, "bool", "PATH"),
                "development.vscode.version": Metric("1.150.0-1", "text", "package-manager"),
                "development.vscode.path": Metric("/usr/bin/code", "text", "PATH"),
            }, job="inventory")

            data = json.loads((Path(tmp) / "development-telemetry.json").read_text())
            vscode = data["metrics"]["development.vscode"]
            self.assertNotIn("error", vscode)
            self.assertEqual(vscode["version"]["value"], "1.150.0-1")
            self.assertFalse(vscode["version"]["stale"])

    def test_legacy_development_cache_migrates_to_grouped_stale_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "development-telemetry.json").write_text(json.dumps({
                "schema_version": 1,
                "device": "development",
                "updated_at": 10.0,
                "metrics": {
                    "development.vscode.available": {
                        "value": True, "unit": "bool", "source": "PATH",
                        "collected_at": 9.0, "stale": False, "job": "inventory",
                    },
                    "development.vscode.error": {
                        "value": "exit status 1", "unit": "text", "source": "version-command",
                        "collected_at": 8.0, "stale": False, "job": "inventory",
                    },
                },
            }))
            cache = CacheManager(root)
            cache.publish_failure("development", "inventory")
            data = json.loads((root / "development-telemetry.json").read_text())
            vscode = data["metrics"]["development.vscode"]
            self.assertTrue(vscode["available"]["stale"])
            self.assertTrue(vscode["error"]["stale"])
            self.assertEqual(vscode["error"]["value"], "exit status 1")

    def test_development_failure_marks_nested_inventory_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = CacheManager(Path(tmp))
            cache.publish("development", {
                "development.python3.available": Metric(True, "bool", "PATH"),
                "development.python3.version": Metric("Python 3.14.2", "text", "version-command"),
            }, collected_at=123.0, job="inventory")
            cache.publish_failure("development", "inventory")
            data = json.loads((Path(tmp) / "development-telemetry.json").read_text())
            python = data["metrics"]["development.python3"]
            self.assertTrue(python["available"]["stale"])
            self.assertTrue(python["version"]["stale"])
            self.assertEqual(python["version"]["collected_at"], 123.0)

    def test_batch_coalesces_multiple_metric_updates_to_one_atomic_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = CacheManager(Path(tmp))
            writes = []
            original_write_now = cache._write_now

            def count_write(device, document):
                writes.append(device)
                original_write_now(device, document)

            cache._write_now = count_write
            with cache.batch():
                cache.publish("cpu", {"cpu.temperature_c": Metric(55.0, "°C", "hwmon")}, job="temperature")
                cache.publish("cpu", {"cpu.usage_total": Metric(10.0, "%", "procfs")}, job="usage")
                self.assertEqual(writes, [])

            self.assertEqual(writes, ["cpu"])
            data = json.loads((Path(tmp) / "cpu-telemetry.json").read_text())
            self.assertEqual(data["metrics"]["cpu.temperature_c"]["value"], 55.0)
            self.assertEqual(data["metrics"]["cpu.usage_total"]["value"], 10.0)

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
                cache.publish("cpu", {"cpu.temperature_c": Metric(55.0, "°C")}, job="temperature")
                cache.publish("memory", {"memory.ram.total_bytes": Metric(1024, "B")}, job="usage")

            self.assertEqual(writes, ["cpu", "memory"])

    def test_rejects_cross_device_metric(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                CacheManager(Path(tmp)).publish("cpu", {"gpu.temperature_c": Metric(1, "°C")})


if __name__ == "__main__":
    unittest.main()
