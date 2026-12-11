import json
import tempfile
import unittest
from pathlib import Path
from core.config import ConfigurationError, load_configuration

class ConfigTests(unittest.TestCase):
    def test_loads_global_and_device_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); (root / "devices").mkdir()
            (root / "scheduler.json").write_text(json.dumps({"schema_version": 1, "scheduler": {"max_workers": 2, "max_pending_tasks": 0, "max_subprocesses": 1}}))
            (root / "devices/cpu.json").write_text(json.dumps({"schema_version": 1, "device": "cpu", "jobs": [{"name": "usage", "collector": "cpu.collect_utilization", "enabled": True, "interval_ms": 1000}]}))
            config, jobs = load_configuration(root)
            self.assertEqual(config["scheduler"]["max_workers"], 2)
            self.assertEqual((jobs[0].device, jobs[0].name), ("cpu", "usage"))

    def test_rejects_duplicate_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); (root / "devices").mkdir()
            (root / "scheduler.json").write_text('{"schema_version":1,"scheduler":{}}')
            item = {"schema_version": 1, "device": "cpu", "jobs": [{"name": "x", "collector": "a", "interval_ms": 1}]}
            (root / "devices/a.json").write_text(json.dumps(item))
            (root / "devices/b.json").write_text(json.dumps(item))
            with self.assertRaises(ConfigurationError): load_configuration(root)

    def test_diagnostics_enabled_must_be_boolean(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); (root / "devices").mkdir()
            (root / "scheduler.json").write_text(json.dumps({"schema_version": 1, "scheduler": {}, "diagnostics": {"enabled": "yes"}}))
            with self.assertRaisesRegex(ConfigurationError, "diagnostics.enabled"):
                load_configuration(root)

if __name__ == "__main__": unittest.main()
