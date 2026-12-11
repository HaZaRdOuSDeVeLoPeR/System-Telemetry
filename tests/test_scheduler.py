import tempfile
import unittest
from pathlib import Path
from core.scheduler import Scheduler
from core.executor import ExecutionManager
from core.models import JobSpec
import collectors

class SchedulerTests(unittest.TestCase):
    def test_process_execution_uses_registered_collector(self):
        root = Path(__file__).resolve().parents[1]
        manager = ExecutionManager(root, max_workers=1, max_subprocesses=1)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                proc = Path(tmp)
                (proc / "cpuinfo").write_text("vendor_id : AuthenticAMD\nmodel name : AMD Ryzen 5 7600X\n")
                job = JobSpec("cpu", "identity", "cpu.collect_metric", 60000, 3000, True, "process", 50,
                              {"proc_root": str(proc), "sys_root": str(proc / "sys"),
                               "metric": {"name": "cpu_identity", "source": "procfs", "fields": ["vendor_id", "model_name"]}})
                result = manager.submit(job, job.settings).result(timeout=5)
            self.assertIn("cpu.model", result)
        finally:
            manager.shutdown()

    def test_scheduler_constructs_one_shared_execution_manager(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); (root / "config/devices").mkdir(parents=True)
            (root / "config/scheduler.json").write_text('{"schema_version":1,"scheduler":{"max_workers":3,"max_pending_tasks":2,"max_subprocesses":1,"cache_directory":"' + str(root / 'cache') + '"}}')
            (root / "config/devices/cpu.json").write_text('{"schema_version":1,"device":"cpu","jobs":[{"name":"identity","collector":"cpu.collect_metric","enabled":true,"interval_ms":600000,"settings":{"metric":{"name":"cpu_identity","source":"procfs","fields":["model_name"]}}}]}')
            scheduler = Scheduler(root)
            self.assertEqual(scheduler.max_outstanding, 5)
            self.assertEqual(len(scheduler.jobs), 1)
            scheduler.executor.shutdown()

if __name__ == "__main__": unittest.main()
