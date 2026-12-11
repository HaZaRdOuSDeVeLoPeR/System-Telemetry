import tempfile
import threading
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import patch
from core.scheduler import RunningJob, Scheduler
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

    def test_executor_start_callback_waits_until_queued_job_starts(self):
        root = Path(__file__).resolve().parents[1]
        manager = ExecutionManager(root, max_workers=1, max_subprocesses=1)
        release_first = threading.Event()
        first_started = threading.Event()
        second_started = threading.Event()
        job = JobSpec("cpu", "identity", "cpu.collect_metric", 60000, 3000, True, "thread", 50, {})

        def blocking_collector(_settings):
            release_first.wait(timeout=3)
            return {}

        try:
            with patch("core.executor.get_collector", return_value=blocking_collector):
                first = manager.submit(job, {}, on_start=lambda _started: first_started.set())
                self.assertTrue(first_started.wait(timeout=1))
                second = manager.submit(job, {}, on_start=lambda _started: second_started.set())
                self.assertFalse(second_started.wait(timeout=0.05))
                release_first.set()
                first.result(timeout=2)
                second.result(timeout=2)
                self.assertTrue(second_started.is_set())
        finally:
            release_first.set()
            manager.shutdown()

    def test_queued_job_timeout_starts_only_after_future_begins_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config/devices").mkdir(parents=True)
            (root / "config/scheduler.json").write_text(
                '{"schema_version":1,"scheduler":{"max_workers":1,"max_pending_tasks":1,"max_subprocesses":1,"cache_directory":"'
                + str(root / "cache") + '"}}'
            )
            (root / "config/devices/cpu.json").write_text(
                '{"schema_version":1,"device":"cpu","jobs":[{"name":"identity","collector":"cpu.collect_metric",'
                '"enabled":true,"interval_ms":60000,"timeout_ms":1000,"settings":{"metric":{"name":"cpu_identity",'
                '"source":"procfs","fields":["model_name"]}}}]}'
            )
            scheduler = Scheduler(root)
            try:
                job = scheduler.jobs[0]
                future = Future()
                running = RunningJob(job, future, submitted=0.0)
                scheduler.running[(job.device, job.name)] = running

                scheduler._check_timeouts(10.0)
                self.assertFalse(running.timed_out)
                self.assertIsNone(running.started)

                # The executor's start callback sets the timestamp only when
                # the queued callable actually begins executing.
                running.started = 10.0
                scheduler._check_timeouts(10.0)
                self.assertFalse(running.timed_out)

                scheduler._check_timeouts(11.001)
                self.assertTrue(running.timed_out)
            finally:
                scheduler.executor.shutdown()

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
