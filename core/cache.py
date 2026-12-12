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

    # Retired aggregate GPU metrics are removed when an existing cache is loaded.
    # Their replacements are the scalar gpu.pcie.* and gpu.sensor_status.* metrics.
    _RETIRED_METRICS = {"gpu": {"gpu.pcie", "gpu.sensor_status"}}
    def __init__(self, directory: Path, mode: int = 0o644):
        self.directory = directory
        self.mode = mode
        self._lock = threading.RLock()
        self._documents: dict[str, dict[str, Any]] = {}
        self._batch_depth = 0
        self._dirty_devices: set[str] = set()
        self._migration_dirty: set[str] = set()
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
                # Job execution state is not part of the telemetry contract.
                # Values loaded from a previous service lifetime are stale until
                # their owning job successfully refreshes them.
                migrated = existing.pop("jobs", None) is not None
                for retired_name in self._RETIRED_METRICS.get(device, set()):
                    if existing["metrics"].pop(retired_name, None) is not None:
                        migrated = True
                for record in existing["metrics"].values():
                    if not isinstance(record, dict):
                        continue
                    for obsolete_field in ("status", "error", "last_attempt_at"):
                        if obsolete_field in record:
                            record.pop(obsolete_field)
                            migrated = True
                    if record.get("stale") is not True:
                        record["stale"] = True
                        migrated = True
                self._documents[device] = existing
                if migrated:
                    self._migration_dirty.add(device)
            except (OSError, ValueError, TypeError):
                self._documents[device] = {"schema_version": 1, "device": device, "updated_at": None, "metrics": {}}
        return self._documents[device]

    def publish(
        self,
        device: str,
        values: dict[str, Metric],
        collected_at: float | None = None,
        job: str | None = None,
    ) -> None:
        timestamp = time.time() if collected_at is None else collected_at
        with self._lock:
            document = self._document(device)
            for name, metric in values.items():
                if not name.startswith(device + "."):
                    raise ValueError(f"metric {name!r} is outside device namespace {device!r}")
                record = {
                    "value": metric.value,
                    "unit": metric.unit,
                    "source": metric.source,
                    "collected_at": timestamp,
                    "stale": False,
                }
                if job is not None:
                    record["job"] = job
                document["metrics"][name] = record
            document["updated_at"] = timestamp
            self._migration_dirty.discard(device)
            self._write(device, document)

    def publish_failure(self, device: str, job: str) -> None:
        """Mark the last-known metrics from a failed job stale.

        The metric value and its successful collection timestamp are retained.
        Metrics without a known owner are left untouched; cache migration marks
        pre-ownership records stale conservatively.
        """
        with self._lock:
            document = self._document(device)
            changed = device in self._migration_dirty
            for record in document["metrics"].values():
                if not isinstance(record, dict) or record.get("job") != job:
                    continue
                if record.get("stale") is not True:
                    record["stale"] = True
                    changed = True
            if changed:
                document["updated_at"] = time.time()
                self._migration_dirty.discard(device)
                self._write(device, document)

    def _write(self, device: str, document: dict[str, Any]) -> None:
        self._migration_dirty.discard(device)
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
