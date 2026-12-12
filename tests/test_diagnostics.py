import json
import tempfile
import time
import unittest
from pathlib import Path

from core.cache import CacheManager
from core.diagnostics import DiagnosticsManager
from core.models import Metric
from core.scheduler import Scheduler
import collectors  # register built-in device collectors


class DiagnosticsTests(unittest.TestCase):
    def test_disabled_diagnostics_create_no_manager_or_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "run").mkdir()
            (root / "run/diagnostics.json").write_text("stale diagnostics")
            (root / "config/devices").mkdir(parents=True)
            (root / "config/scheduler.json").write_text(json.dumps({
                "schema_version": 1,
                "scheduler": {"cache_directory": str(root / "run")},
            }))
            scheduler = Scheduler(root)
            try:
                self.assertIsNone(scheduler.diagnostics)
                self.assertFalse((root / "run/diagnostics.json").exists())
            finally:
                scheduler.executor.shutdown()

    def _make_scheduler(self, root: Path, diagnostics_enabled: bool):
        config = root / "config"
        (config / "devices").mkdir(parents=True)
        proc = root / "proc"
        proc.mkdir()
        (proc / "cpuinfo").write_text("vendor_id : AuthenticAMD\nmodel name : AMD Ryzen 5 7600X\n")
        (config / "scheduler.json").write_text(json.dumps({
            "schema_version": 1,
            "scheduler": {"max_workers": 1, "max_pending_tasks": 0,
                          "max_subprocesses": 1, "cache_directory": str(root / "run")},
            "diagnostics": {"enabled": diagnostics_enabled},
        }))
        (config / "devices/cpu.json").write_text(json.dumps({
            "schema_version": 1, "device": "cpu", "jobs": [{
                "name": "identity", "collector": "cpu.collect_metric", "interval_ms": 60000,
                "settings": {"sys_root": str(root / "sys"), "proc_root": str(proc),
                             "metric": {"name": "cpu_identity", "source": "procfs", "fields": ["model_name"]}},
            }],
        }))
        return Scheduler(root)

    def test_successful_job_keeps_profiling_out_of_device_cache_when_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scheduler = self._make_scheduler(root, True)
            try:
                scheduler._schedule_due(time.monotonic())
                future = next(iter(scheduler.running.values())).future
                self.assertIsNotNone(future)
                if future is not None:
                    future.result(timeout=5)
                scheduler._completed()
                diagnostics = json.loads((root / "run/diagnostics.json").read_text())
                self.assertEqual(diagnostics["jobs"]["cpu.identity"]["success_total"], 1)
                device_cache = json.loads((root / "run/cpu-telemetry.json").read_text())
                self.assertNotIn("jobs", device_cache)
                self.assertTrue(all(not record["stale"] for record in device_cache["metrics"].values()))
            finally:
                scheduler.executor.shutdown()

    def test_successful_job_does_not_create_diagnostics_when_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scheduler = self._make_scheduler(root, False)
            try:
                scheduler._schedule_due(time.monotonic())
                future = next(iter(scheduler.running.values())).future
                self.assertIsNotNone(future)
                if future is not None:
                    future.result(timeout=5)
                scheduler._completed()
                self.assertFalse((root / "run/diagnostics.json").exists())
                device_cache = json.loads((root / "run/cpu-telemetry.json").read_text())
                self.assertNotIn("jobs", device_cache)
                self.assertTrue(all(not record["stale"] for record in device_cache["metrics"].values()))
            finally:
                scheduler.executor.shutdown()


    def test_enabled_diagnostics_are_written_separately(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = DiagnosticsManager(root)
            manager.record("cpu", "usage", "success", duration_ms=2.5, metrics=12)
            data = json.loads((root / "diagnostics.json").read_text())
            self.assertEqual(data["jobs"]["cpu.usage"]["success_total"], 1)
            self.assertEqual(data["jobs"]["cpu.usage"]["last_duration_ms"], 2.5)
            self.assertNotIn("jobs", data.get("metrics", {}))

    def test_device_cache_does_not_retain_old_profiling_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.mkdir(exist_ok=True)
            (root / "cpu-telemetry.json").write_text(json.dumps({
                "schema_version": 1, "device": "cpu", "updated_at": None,
                "metrics": {}, "jobs": {"usage": {
                    "status": "success", "duration_ms": 4.2, "metrics": 3,
                    "missed_deadlines": 1,
                }},
            }))
            cache = CacheManager(root)
            cache.publish("cpu", {"cpu.usage_total": Metric(10.0, "%", "procfs")}, job="usage")
            data = json.loads((root / "cpu-telemetry.json").read_text())
            self.assertNotIn("jobs", data)
            self.assertFalse(data["metrics"]["cpu.usage_total"]["stale"])


if __name__ == "__main__":
    unittest.main()
