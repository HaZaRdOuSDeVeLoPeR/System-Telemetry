from __future__ import annotations
import json
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from .models import Metric

class CacheManager:
    """Single-writer, per-device JSON caches with atomic visibility."""
    def __init__(self, directory: Path, mode: int = 0o644):
        self.directory = directory
        self.mode = mode
        self._lock = threading.RLock()
        self._documents: dict[str, dict[str, Any]] = {}
        self._batch_depth = 0
        self._dirty_devices: set[str] = set()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o755)

    @contextmanager
    def batch(self):
        """Coalesce cache mutations and publish each dirty device once on exit."""
        with self._lock:
            self._batch_depth += 1
            try:
                yield self
            finally:
                self._batch_depth -= 1
                if self._batch_depth == 0:
                    for device in sorted(self._dirty_devices):
                        self._write_now(device, self._documents[device])
                        self._dirty_devices.discard(device)

    def _document(self, device: str) -> dict[str, Any]:
        if device not in self._documents:
            path = self.directory / f"{device}-telemetry.json"
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(existing, dict) or existing.get("schema_version") != 1 or not isinstance(existing.get("metrics"), dict):
                    raise ValueError("invalid cache schema")
                # Detailed execution profiling belongs in diagnostics.json,
                # never in the per-device telemetry document.
                existing_jobs = existing.get("jobs", {})
                if isinstance(existing_jobs, dict):
                    for job_record in existing_jobs.values():
                        if isinstance(job_record, dict):
                            for field in ("duration_ms", "metrics", "missed_deadlines"):
                                job_record.pop(field, None)
                self._documents[device] = existing
            except (OSError, ValueError, TypeError):
                self._documents[device] = {"schema_version": 1, "device": device, "updated_at": None, "metrics": {}}
        return self._documents[device]

    def publish(self, device: str, values: dict[str, Metric], collected_at: float | None = None) -> None:
        timestamp = time.time() if collected_at is None else collected_at
        with self._lock:
            document = self._document(device)
            for name, metric in values.items():
                if not name.startswith(device + "."):
                    raise ValueError(f"metric {name!r} is outside device namespace {device!r}")
                document["metrics"][name] = {
                    "value": metric.value, "unit": metric.unit,
                    "source": metric.source, "collected_at": timestamp,
                    "status": "ok", "error": None,
                }
            document["updated_at"] = timestamp
            self._write(device, document)

    def publish_failure(self, device: str, metric_names: list[str], message: str) -> None:
        with self._lock:
            document = self._document(device)
            timestamp = time.time()
            for name in metric_names:
                if not name.startswith(device + "."):
                    continue
                record = document["metrics"].setdefault(name, {"value": None, "unit": "", "source": "", "collected_at": None})
                record["status"] = "error"
                record["last_attempt_at"] = timestamp
                record["error"] = message[:1000]
            document["updated_at"] = timestamp
            self._write(device, document)

    def publish_job_status(self, device: str, job: str, status: str, **details: Any) -> None:
        with self._lock:
            document = self._document(device)
            jobs = document.setdefault("jobs", {})
            jobs[job] = {"status": status, "updated_at": time.time(), **details}
            document["updated_at"] = time.time()
            self._write(device, document)

    def _write(self, device: str, document: dict[str, Any]) -> None:
        if self._batch_depth:
            self._dirty_devices.add(device)
            return
        self._write_now(device, document)

    def _write_now(self, device: str, document: dict[str, Any]) -> None:
        destination = self.directory / f"{device}-telemetry.json"
        fd, temporary = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=self.directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(document, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                stream.write("\n")
                stream.flush()
                os.fchmod(stream.fileno(), self.mode)
            os.replace(temporary, destination)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
