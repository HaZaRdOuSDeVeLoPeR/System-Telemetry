"""NVMe temperature, since-boot I/O, and SMART/Health telemetry."""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from helpers.common import metric, run_command

DATA_UNIT_BYTES = 512000
DEFAULT_BASELINE_PATH = Path("/var/lib/system-telemetry/nvme-baseline.json")


def _controllers(settings):
    configured = settings.get("nvme_devices")
    if isinstance(configured, list) and configured:
        return [str(x) for x in configured]
    root = Path("/sys/class/nvme")
    found = sorted(
        p.name for p in root.glob("nvme[0-9]*")
        if re.fullmatch(r"nvme[0-9]+", p.name)
    )
    return [f"/dev/{name}" for name in found] or [settings.get("nvme_device", "/dev/nvme0")]


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _read_smart(device, timeout_ms):
    raw = run_command(
        ["nvme", "log", "smart", device, "--output-format=json"],
        timeout_ms,
    )
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("nvme-cli returned a non-object JSON document")
    return data


def _controller_name(device, settings):
    configured = settings.get("nvme_sysfs_name", "auto")
    if configured not in (None, "", "auto") and len(_controllers(settings)) == 1:
        return str(configured)
    match = re.search(r"(nvme[0-9]+)", Path(device).name)
    return match.group(1) if match else None


def _hwmon_temperature(name):
    if not name:
        return None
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
    if not candidates:
        return None
    try:
        return float(candidates[0].read_text().strip()) / 1000
    except (OSError, ValueError):
        return None

def _sysfs_model(name):
    if not name:
        return None
    try:
        value = (Path("/sys/class/nvme") / name / "model").read_text(encoding="utf-8").strip()
        return value or None
    except OSError:
        return None

def _sysfs_capacity_gib(name):
    if not name:
        return None
    root = Path("/sys/class/nvme") / name
    total_sectors = 0
    found = False
    for ns_size in root.glob(f"{name}n*/size"):
        try:
            total_sectors += int(ns_size.read_text(encoding="utf-8").strip())
            found = True
        except (OSError, ValueError):
            continue
    if not found:
        return None
    # Linux sysfs block 'size' is always reported in 512-byte sectors
    return round((total_sectors * 512) / (1024 ** 3), 2)


def _boot_id():
    value = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    if not value:
        raise RuntimeError("kernel boot ID is unavailable")
    return value


def _write_baseline(path, data):
    path = Path(path)
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    if path.parent.is_symlink() or not path.parent.is_dir():
        raise RuntimeError(f"unsafe NVMe baseline directory: {path.parent}")
    if path.is_symlink():
        raise RuntimeError(f"NVMe baseline path must not be a symlink: {path}")
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, separators=(",", ":"), allow_nan=False)
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _since_boot(devices, settings):
    """Return aggregate data read/written since this boot and persist first samples."""
    path = Path(settings.get("nvme_baseline_path", DEFAULT_BASELINE_PATH))
    try:
        if path.is_symlink():
            raise RuntimeError(f"NVMe baseline path must not be a symlink: {path}")
        previous = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(previous, dict):
            previous = {}
    except FileNotFoundError:
        previous = {}
    except (OSError, ValueError, TypeError):
        previous = {}

    boot_id = _boot_id()
    if previous.get("boot_id") != boot_id or not isinstance(previous.get("controllers"), dict):
        previous = {"boot_id": boot_id, "controllers": {}}

    baselines = previous["controllers"]
    total_reads = 0
    total_writes = 0
    have_reads = False
    have_writes = False
    changed = False

    for item in devices:
        device = item["device"]
        data = item["data"]
        current = {
            key: _number(data.get(key))
            for key in ("data_units_read", "data_units_written")
        }
        baseline = baselines.get(device)
        if not isinstance(baseline, dict):
            baseline = {}
        updated = dict(baseline)
        for key, current_value in current.items():
            if current_value is None:
                continue
            initial = _number(baseline.get(key))
            if initial is None or current_value < initial:
                # First observation this boot, or a counter reset/replacement.
                delta = 0
                updated[key] = current_value
                changed = True
            else:
                delta = current_value - initial
            if key == "data_units_read":
                total_reads += delta
                have_reads = True
            else:
                total_writes += delta
                have_writes = True
        if updated != baseline:
            baselines[device] = updated
            changed = True

    if changed or not path.exists():
        _write_baseline(path, previous)

    reads_gib = round(total_reads * DATA_UNIT_BYTES / (1024 ** 3), 2) if have_reads else None
    writes_gib = round(total_writes * DATA_UNIT_BYTES / (1024 ** 3), 2) if have_writes else None
    return reads_gib, writes_gib


def collect_dynamic(s):
    controllers = _controllers(s)
    per_device_timeout = max(50, s["timeout_ms"] // max(1, len(controllers)))
    devices = []
    errors = []
    for device in controllers:
        try:
            devices.append({"device": device, "data": _read_smart(device, per_device_timeout)})
        except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
            errors.append({"device": device, "error": str(exc)})
    if errors or len(devices) != len(controllers):
        details = "; ".join(x["device"] + ": " + x["error"] for x in errors)
        raise RuntimeError("unable to read all NVMe SMART logs: " + details)
    if not devices:
        raise RuntimeError("no NVMe controllers were available")

    temperature_c = None
    for item in devices:
        name = _controller_name(item["device"], s)
        temperature_c = _hwmon_temperature(name)
        if temperature_c is None:
            temperature_k = _number(item["data"].get("temperature"))
            if temperature_k is not None:
                temperature_c = temperature_k - 273.15
        if temperature_c is not None:
            break

    reads_gib, writes_gib = _since_boot(devices, s)
    return {
        "disk.temperature_c": metric(
            round(temperature_c, 1) if temperature_c is not None else None, "°C"
        ),
        "disk.reads_since_boot_gib": metric(reads_gib, "GiB"),
        "disk.writes_since_boot_gib": metric(writes_gib, "GiB"),
    }


def collect_static(s):
    timeout = s["timeout_ms"]
    devices = []
    errors = []
    controllers = _controllers(s)
    per_device_timeout = max(50, timeout // max(1, len(controllers)))
    for device in controllers:
        try:
            data = _read_smart(device, per_device_timeout)
            devices.append({"device": device, **data})
        except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
            errors.append({"device": device, "error": str(exc)})
    if not devices:
        raise RuntimeError(
            "unable to read NVMe SMART log: "
            + "; ".join(x["device"] + ": " + x["error"] for x in errors)
        )

    # Preserve the existing disk.* health metrics for Fastfetch compatibility.
    h = devices[0]
    ctrl_name = _controller_name(h["device"], s)
    model = _sysfs_model(_controller_name(h["device"], s))
    capacity_gib = _sysfs_capacity_gib(ctrl_name)
    used = _number(h.get("percent_used", h.get("percentage_used")))
    reads = _number(h.get("data_units_read"))
    writes = _number(h.get("data_units_written"))
    tb = lambda n: round(n * DATA_UNIT_BYTES / 1e12, 2) if n is not None else None
    remaining = max(0, 100 - used) if used is not None else None
    value = lambda *keys: next(
        (_number(h.get(key)) for key in keys if _number(h.get(key)) is not None),
        None,
    )
    return {
        "disk.model": metric(model, "text"),
        "disk.capacity": metric(capacity_gib, "GiB"),
        "disk.endurance_used_pct": metric(used, "%"),
        "disk.endurance_remaining_pct": metric(remaining, "%"),
        "disk.total_reads_tb": metric(tb(reads), "TB"),
        "disk.total_writes_tb": metric(tb(writes), "TB"),
        "disk.available_spare_pct": metric(value("avail_spare", "available_spare"), "%"),
        "disk.spare_threshold_pct": metric(value("spare_thresh", "available_spare_threshold"), "%"),
        "disk.critical_warning": metric(value("critical_warning"), "bitfield"),
        "disk.power_cycles": metric(value("power_cycles"), "count"),
        "disk.power_on_hours": metric(value("power_on_hours"), "hours"),
        "disk.unsafe_shutdowns": metric(value("unsafe_shutdowns"), "count"),
        "disk.media_errors": metric(value("media_errors"), "count"),
        "disk.error_log_entries": metric(value("num_err_log_entries"), "count"),
        "disk.controller_busy_minutes": metric(value("ctrl_busy_time", "controller_busy_time"), "minutes"),
        "disk.warning_temperature_time_min": metric(value("warning_temp_time"), "minutes"),
        "disk.critical_temperature_time_min": metric(value("critical_comp_time"), "minutes"),
    }
