from __future__ import annotations
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, Future
from pathlib import Path
from typing import Any
from .models import JobSpec, Metric
from .registry import get_collector

class ExecutionManager:
    def __init__(self, root: Path, max_workers: int, max_subprocesses: int):
        self.root = root
        self.threads = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="telemetry")
        self.processes = ThreadPoolExecutor(max_workers=max_subprocesses, thread_name_prefix="telemetry-process")

    def submit(
        self, job: JobSpec, settings: dict[str, Any],
        on_start: Callable[[float], None] | None = None,
    ) -> Future:
        if job.execution == "process":
            return self.processes.submit(self._run_process, job, settings, on_start)
        return self.threads.submit(self._run_thread, job, settings, on_start)

    @staticmethod
    def _run_thread(
        job: JobSpec, settings: dict[str, Any],
        on_start: Callable[[float], None] | None,
    ) -> dict[str, Metric]:
        if on_start is not None:
            on_start(time.monotonic())
        return get_collector(job.collector)(settings)

    def _run_process(
        self, job: JobSpec, settings: dict[str, Any],
        on_start: Callable[[float], None] | None = None,
    ) -> dict[str, Metric]:
        if on_start is not None:
            on_start(time.monotonic())
        payload = json.dumps({"collector": job.collector, "settings": settings}, allow_nan=False)
        process = subprocess.Popen(
            [sys.executable, "-m", "core.process_worker"], cwd=self.root,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True,
        )
        try:
            stdout, stderr = process.communicate(payload, timeout=job.timeout_ms / 1000.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise TimeoutError(f"subprocess exceeded {job.timeout_ms} ms")
        if process.returncode != 0:
            raise RuntimeError((stderr or stdout or f"exit status {process.returncode}").strip()[-4000:])
        decoded = json.loads(stdout)
        return {name: Metric(item["value"], item.get("unit", ""), item.get("source", "")) for name, item in decoded.items()}

    def shutdown(self) -> None:
        self.threads.shutdown(wait=True, cancel_futures=True)
        self.processes.shutdown(wait=True, cancel_futures=True)
