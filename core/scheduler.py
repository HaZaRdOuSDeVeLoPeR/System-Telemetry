from __future__ import annotations
import logging
import signal
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from .cache import CacheManager
from .config import load_configuration
from .executor import ExecutionManager
from .diagnostics import DiagnosticsManager
from .models import JobSpec, Metric
from .registry import get_collector

LOG = logging.getLogger("system_telemetry")

@dataclass
class RunningJob:
    spec: JobSpec
    future: Future | None
    submitted: float
    started: float | None = None
    timed_out: bool = False

class Scheduler:
    def __init__(self, root: Path, config_dir: Path | None = None):
        self.root = root.resolve()
        self.config_dir = config_dir or self.root / "config"
        self.global_config, self.jobs = load_configuration(self.config_dir)
        settings = self.global_config["scheduler"]
        cache_directory = Path(settings.get("cache_directory", "/run/system-telemetry"))
        self.cache = CacheManager(cache_directory)
        diagnostics = self.global_config.get("diagnostics", {"enabled": False})
        self.diagnostics = DiagnosticsManager(cache_directory) if diagnostics.get("enabled", False) else None
        if self.diagnostics is None:
            (cache_directory / "diagnostics.json").unlink(missing_ok=True)
        self.executor = ExecutionManager(self.root, settings.get("max_workers", 4), settings.get("max_subprocesses", 1))
        self.max_outstanding = settings.get("max_workers", 4) + settings.get("max_pending_tasks", 16)
        self.condition = threading.Condition()
        self.stop_event = threading.Event()
        self.running: dict[tuple[str, str], RunningJob] = {}
        now = time.monotonic()
        self.deadlines = {(job.device, job.name): now for job in self.jobs}
        self._signal_received = False

    def request_stop(self, *_args: Any) -> None:
        self.stop_event.set()
        with self.condition:
            self.condition.notify_all()

    def _settings(self, job: JobSpec) -> dict[str, Any]:
        values = dict(job.settings or {})
        values.setdefault("sys_root", "/sys")
        values.setdefault("proc_root", "/proc")
        return values

    def _advance_deadline(self, key: tuple[str, str], job: JobSpec, now: float) -> None:
        interval = job.interval_ms / 1000.0
        next_deadline = self.deadlines[key] + interval
        if next_deadline <= now:
            missed = int((now - next_deadline) // interval) + 1
            next_deadline += missed * interval
            if self.diagnostics is not None:
                self.diagnostics.record(job.device, job.name, "skipped_deadline", missed_deadlines=missed)
        self.deadlines[key] = next_deadline

    def _completed(self) -> None:
        for key, running in list(self.running.items()):
            if running.future is None or not running.future.done():
                continue
            del self.running[key]
            job = running.spec
            if running.timed_out:
                # The timeout was already published by the scheduler watchdog.
                # Discard the eventual result without double-counting it as an error.
                continue
            try:
                assert running.future is not None
                result = running.future.result()
                if not isinstance(result, dict):
                    raise TypeError("collector must return a metric dictionary")
                for name, metric in result.items():
                    if not name.startswith(job.device + "."):
                        raise ValueError(f"collector emitted metric outside {job.device} namespace: {name}")
                    if not isinstance(metric, Metric):
                        raise TypeError(f"collector returned invalid metric record for {name}")
                self.cache.publish(job.device, result, job=job.name)
                if self.diagnostics is not None:
                    started = running.started if running.started is not None else running.submitted
                    self.diagnostics.record(job.device, job.name, "success", duration_ms=round((time.monotonic()-started)*1000, 3), metrics=len(result))
            except Exception as exc:
                timed_out = isinstance(exc, TimeoutError)
                status = "timeout" if timed_out else "error"
                LOG.warning("job %s.%s %s: %s", job.device, job.name, status, exc)
                self.cache.publish_failure(job.device, job.name)
                if self.diagnostics is not None:
                    started = running.started if running.started is not None else running.submitted
                    self.diagnostics.record(job.device, job.name, status, duration_ms=round((time.monotonic()-started)*1000, 3), error=None if timed_out else str(exc)[:1000])

    def _check_timeouts(self, now: float) -> None:
        """Apply execution timeouts only after a worker has actually started.

        Futures may spend time queued in either executor. Queue delay is not
        collector execution time and must not cause a job to time out before
        its callable has begun.
        """
        for running in self.running.values():
            if running.timed_out or running.started is None:
                continue
            if (now - running.started) * 1000 > running.spec.timeout_ms:
                running.timed_out = True
                self.cache.publish_failure(running.spec.device, running.spec.name)
                if self.diagnostics is not None:
                    self.diagnostics.record(
                        running.spec.device, running.spec.name, "timeout",
                        timeout_ms=running.spec.timeout_ms,
                    )

    def _schedule_due(self, now: float) -> None:
        due = [job for job in self.jobs if self.deadlines[(job.device, job.name)] <= now]
        due.sort(key=lambda item: (item.priority, self.deadlines[(item.device, item.name)], item.device, item.name))
        for job in due:
            key = (job.device, job.name)
            if key in self.running:
                self._advance_deadline(key, job, now)
                if self.diagnostics is not None:
                    self.diagnostics.record(job.device, job.name, "skipped_overlap")
                continue
            if len(self.running) >= self.max_outstanding:
                self._advance_deadline(key, job, now)
                if self.diagnostics is not None:
                    self.diagnostics.record(job.device, job.name, "skipped_capacity")
                continue
            running = RunningJob(job, None, now)
            try:
                future = self.executor.submit(
                    job, self._settings(job),
                    on_start=lambda started, state=running: setattr(state, "started", started),
                )
            except Exception as exc:
                self.cache.publish_failure(job.device, job.name)
                if self.diagnostics is not None:
                    self.diagnostics.record(job.device, job.name, "error", error=str(exc)[:1000])
                self._advance_deadline(key, job, now)
                continue
            running.future = future
            self.running[key] = running
            future.add_done_callback(lambda _future: self._notify())
            self._advance_deadline(key, job, now)

    def _notify(self) -> None:
        with self.condition:
            self.condition.notify_all()

    def run(self) -> None:
        LOG.info("scheduler started: %d enabled jobs", len(self.jobs))
        try:
            while not self.stop_event.is_set():
                with self.cache.batch():
                    now = time.monotonic()
                    self._completed()
                    self._check_timeouts(now)
                    self._schedule_due(now)
                    if self.stop_event.is_set():
                        break
                    next_deadline = min(self.deadlines.values(), default=now + 1.0)
                    delay = max(0.01, min(1.0, next_deadline - time.monotonic()))
                with self.condition:
                    self.condition.wait(timeout=delay)
        finally:
            self.executor.shutdown()
            with self.cache.batch():
                self._completed()
            LOG.info("scheduler stopped")


def run_service(root: Path, config_dir: Path | None = None) -> int:
    scheduler = Scheduler(root, config_dir)
    signal.signal(signal.SIGTERM, scheduler.request_stop)
    signal.signal(signal.SIGINT, scheduler.request_stop)
    scheduler.run()
    return 0
