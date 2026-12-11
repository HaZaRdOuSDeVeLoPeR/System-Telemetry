from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any


class DiagnosticsManager:
    """Optional scheduler diagnostics, stored separately from device caches."""

    def __init__(self, directory: Path):
        self.path = directory / "diagnostics.json"
        self._lock = threading.Lock()
        self._document: dict[str, Any] = {
            "schema_version": 1,
            "updated_at": None,
            "jobs": {},
        }

    def record(self, device: str, job: str, status: str, *, duration_ms: float | None = None,
               error: str | None = None, **details: Any) -> None:
        now = time.time()
        key = f"{device}.{job}"
        with self._lock:
            record = self._document["jobs"].setdefault(key, {
                "runs_total": 0, "success_total": 0, "errors_total": 0,
                "timeouts_total": 0, "skipped_total": 0,
            })
            if status == "success":
                record["runs_total"] += 1
                record["success_total"] += 1
            elif status in ("error", "timeout"):
                record["runs_total"] += 1
                record["errors_total"] += 1
                if status == "timeout":
                    record["timeouts_total"] += 1
            elif status.startswith("skipped"):
                record["skipped_total"] += 1
            record["last_status"] = status
            record["last_updated_at"] = now
            if duration_ms is not None:
                record["last_duration_ms"] = duration_ms
            if error is not None:
                record["last_error"] = error
            elif status == "success":
                record.pop("last_error", None)
            if details:
                record["last_details"] = details
            self._document["updated_at"] = now
            self._write()

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(self._document, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                stream.write("\n")
                stream.flush()
                os.fchmod(stream.fileno(), 0o644)
            os.replace(temporary, self.path)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
