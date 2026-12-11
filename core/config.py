from __future__ import annotations
import json
import re
from pathlib import Path
from typing import Any
from .models import JobSpec

class ConfigurationError(ValueError):
    pass

def _read_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigurationError(f"cannot read configuration {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ConfigurationError(f"configuration must contain a JSON object: {path}")
    return value

def _positive_int(value: Any, name: str, minimum: int = 1) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ConfigurationError(f"{name} must be an integer >= {minimum}")
    return value

def load_configuration(config_dir: Path) -> tuple[dict[str, Any], list[JobSpec]]:
    global_config = _read_object(config_dir / "scheduler.json")
    if global_config.get("schema_version") != 1:
        raise ConfigurationError("unsupported scheduler configuration schema_version")
    diagnostics = global_config.get("diagnostics", {"enabled": False})
    if not isinstance(diagnostics, dict):
        raise ConfigurationError("diagnostics must be an object")
    if not isinstance(diagnostics.get("enabled", False), bool):
        raise ConfigurationError("diagnostics.enabled must be a boolean")
    scheduler = global_config.get("scheduler")
    if not isinstance(scheduler, dict):
        raise ConfigurationError("scheduler must be an object")
    _positive_int(scheduler.get("max_workers", 4), "scheduler.max_workers")
    _positive_int(scheduler.get("max_pending_tasks", 16), "scheduler.max_pending_tasks", 0)
    _positive_int(scheduler.get("max_subprocesses", 1), "scheduler.max_subprocesses")
    if not isinstance(scheduler.get("execution_overrides", {}), dict):
        raise ConfigurationError("scheduler.execution_overrides must be an object")
    if scheduler.get("default_execution", "thread") not in ("thread", "process"):
        raise ConfigurationError("scheduler.default_execution must be thread or process")
    cache_directory = scheduler.get("cache_directory", "/run/system-telemetry")
    if not isinstance(cache_directory, str) or not cache_directory.startswith("/"):
        raise ConfigurationError("scheduler.cache_directory must be an absolute path")
    jobs: list[JobSpec] = []
    seen: set[tuple[str, str]] = set()
    devices_dir = config_dir / "devices"
    if not devices_dir.is_dir():
        raise ConfigurationError(f"missing device configuration directory: {devices_dir}")
    for path in sorted(devices_dir.glob("*.json")):
        device_config = _read_object(path)
        if device_config.get("schema_version") != 1:
            raise ConfigurationError(f"{path}: unsupported schema_version")
        device = device_config.get("device")
        if not isinstance(device, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", device):
            raise ConfigurationError(f"{path}: device must be a safe lowercase identifier")
        entries = device_config.get("jobs")
        if not isinstance(entries, list):
            raise ConfigurationError(f"{path}: jobs must be an array")
        for entry in entries:
            if not isinstance(entry, dict):
                raise ConfigurationError(f"{path}: each job must be an object")
            name = entry.get("name")
            collector = entry.get("collector")
            if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", name) or not isinstance(collector, str) or not re.fullmatch(r"[a-z][a-z0-9_.]*", collector):
                raise ConfigurationError(f"{path}: each job requires safe name and collector identifiers")
            key = (device, name)
            if key in seen:
                raise ConfigurationError(f"duplicate job: {device}.{name}")
            seen.add(key)
            interval = _positive_int(entry.get("interval_ms"), f"{device}.{name}.interval_ms")
            timeout = _positive_int(entry.get("timeout_ms", 2000), f"{device}.{name}.timeout_ms")
            enabled = entry.get("enabled", True)
            if not isinstance(enabled, bool):
                raise ConfigurationError(f"{device}.{name}.enabled must be boolean")
            execution = entry.get("execution", "default")
            overrides = scheduler.get("execution_overrides", {})
            if execution == "default":
                execution = overrides.get(f"{device}.{name}", scheduler.get("default_execution", "thread"))
            if execution not in ("thread", "process"):
                raise ConfigurationError(f"{device}.{name}.execution must be thread or process")
            priority = entry.get("priority", 50)
            _positive_int(priority, f"{device}.{name}.priority", 0)
            settings = entry.get("settings", {})
            if not isinstance(settings, dict):
                raise ConfigurationError(f"{device}.{name}.settings must be an object")
            jobs.append(JobSpec(device, name, collector, interval, timeout, enabled, execution, priority, settings))
    return global_config, [job for job in jobs if job.enabled]
