"""NVMe temperature and SMART/Health telemetry via nvme-cli."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
	sys.path.insert(0, ROOT)

from helpers.common import metric, run_command


def _controllers(settings):
    configured = settings.get("nvme_devices")
    if isinstance(configured, list) and configured:
        return [str(x) for x in configured]
    root = Path("/sys/class/nvme")
    found = sorted(p.name for p in root.glob("nvme[0-9]*") if re.fullmatch(r"nvme[0-9]+", p.name))
    return [f"/dev/{name}" for name in found] or [settings.get("nvme_device", "/dev/nvme0")]


def collect_temperature(s):
    name = s.get("nvme_sysfs_name", "auto")
    if name in (None, "", "auto"):
        controllers = sorted(p.name for p in Path("/sys/class/nvme").glob("nvme[0-9]*") if re.fullmatch(r"nvme[0-9]+", p.name))
        if not controllers:
            raise RuntimeError("no NVMe controller found under /sys/class/nvme")
        name = controllers[0]
    root = Path("/sys/class/nvme") / name / "device"
    candidates = sorted(root.glob("hwmon/hwmon*/temp1_input"))
    if not candidates:
        for hw in Path("/sys/class/hwmon").glob("hwmon*"):
            try:
                sensor = (hw / "name").read_text().strip().lower()
                link = str((hw / "device").resolve())
            except OSError:
                continue
            if sensor == "nvme" and name in link and (hw / "temp1_input").exists():
                candidates.append(hw / "temp1_input")
    if candidates:
        temperature_c = float(candidates[0].read_text().strip()) / 1000
    else:
        # Some controllers do not expose an hwmon node. Fall back to the
        # NVMe SMART composite temperature (reported by the spec in Kelvin).
        device = _controllers(s)[0]
        raw = run_command(["nvme", "log", "smart", device, "--output-format=json"], s["timeout_ms"])
        data = json.loads(raw)
        temperature_k = _number(data.get("temperature"))
        if temperature_k is None:
            raise RuntimeError(f"NVMe temperature unavailable for {name}")
        temperature_c = temperature_k - 273.15
    return {"storage.temperature_c": metric(round(temperature_c, 1), "°C")}


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def collect_health(s):
    timeout = s["timeout_ms"]
    devices = []
    errors = []
    controllers = _controllers(s)
    per_device_timeout = max(50, timeout // max(1, len(controllers)))
    for device in controllers:
        try:
            raw = run_command(["nvme", "log", "smart", device, "--output-format=json"], per_device_timeout)
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("nvme-cli returned a non-object JSON document")
            devices.append({"device": device, **data})
        except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
            errors.append({"device": device, "error": str(exc)})
    if not devices:
        raise RuntimeError("unable to read NVMe SMART log: " + "; ".join(x["device"] + ": " + x["error"] for x in errors))

    # Preserve the existing single-device Fastfetch metrics using the first
    # successfully queried controller. Full per-controller data is also exposed.
    h = devices[0]
    used = _number(h.get("percent_used", h.get("percentage_used")))
    reads = _number(h.get("data_units_read"))
    writes = _number(h.get("data_units_written"))
    tb = lambda n: round(n * 512000 / 1e12, 2) if n is not None else None
    remaining = max(0, 100 - used) if used is not None else None
    value = lambda *keys: next((_number(h.get(key)) for key in keys if _number(h.get(key)) is not None), None)
    return {
        "storage.endurance_used_pct": metric(used, "%"),
        "storage.endurance_remaining_pct": metric(remaining, "%"),
        "storage.total_reads_tb": metric(tb(reads), "TB"),
        "storage.total_writes_tb": metric(tb(writes), "TB"),
        "storage.available_spare_pct": metric(value("avail_spare", "available_spare"), "%"),
        "storage.spare_threshold_pct": metric(value("spare_thresh", "available_spare_threshold"), "%"),
        "storage.critical_warning": metric(value("critical_warning"), "bitfield"),
        "storage.power_cycles": metric(value("power_cycles"), "count"),
        "storage.power_on_hours": metric(value("power_on_hours"), "hours"),
        "storage.unsafe_shutdowns": metric(value("unsafe_shutdowns"), "count"),
        "storage.media_errors": metric(value("media_errors"), "count"),
        "storage.error_log_entries": metric(value("num_err_log_entries"), "count"),
        "storage.controller_busy_minutes": metric(value("ctrl_busy_time", "controller_busy_time"), "minutes"),
        "storage.warning_temperature_time_min": metric(value("warning_temp_time"), "minutes"),
        "storage.critical_temperature_time_min": metric(value("critical_comp_time"), "minutes"),
        "storage.controllers": metric({"devices": devices, "errors": errors}, "json"),
    }
