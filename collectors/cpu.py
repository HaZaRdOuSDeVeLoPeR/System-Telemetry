"""Generic static and dynamic CPU telemetry collectors.

Sensor-backed CPU metrics are opt-in. Configure exact lm-sensors identifiers
under global.cpu_sensors; this module does not guess chip or sensor names.
"""
from __future__ import annotations

import math
import platform
import re
import statistics
import time
from concurrent.futures import ThreadPoolExecutor

import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
	sys.path.insert(0, ROOT)

from helpers.common import metric
from .sensors import flatten_readings, read_sensor_snapshot

SENSOR_METRICS = {
    "temperature": ("cpu.temperature_c", "°C"),
    "voltage": ("cpu.voltage_v", "V"),
    "power": ("cpu.power_w", "W"),
}

ENERGY_TO_JOULES = {
    "uJ": 1e-6,
    "mJ": 1e-3,
    "J": 1.0,
    "kJ": 1e3,
    "Wh": 3600.0,
    "kWh": 3.6e6,
}
POWER_TO_WATTS = {
    "uW": 1e-6,
    "mW": 1e-3,
    "W": 1.0,
    "kW": 1e3,
}

def _read_cpuinfo(path=Path("/proc/cpuinfo")):
    text = path.read_text(encoding="utf-8", errors="replace")
    records = []
    for block in re.split(r"\n\s*\n", text.strip()):
        record = {}
        for line in block.splitlines():
            if ":" in line:
                key, value = line.split(":", 1)
                record[key.strip()] = value.strip()
        if record:
            records.append(record)
    return records

def _integer_field(records, key):
    values = set()
    for record in records:
        value = record.get(key)
        if value is not None:
            try:
                values.add(int(value))
            except (TypeError, ValueError):
                pass
    return values

def _cache_size_bytes(text):
    match = re.fullmatch(r"\s*(\d+)\s*([KMG]?)\s*", text, re.IGNORECASE)
    if not match:
        raise ValueError(f"unsupported cache size: {text!r}")
    return int(match.group(1)) * {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3}[match.group(2).upper()]

def _collect_cache_totals(root):
    totals = {1: 0, 2: 0, 3: 0}
    seen = set()
    for index in root.glob("cpu[0-9]*/cache/index*"):
        try:
            level = int((index / "level").read_text().strip())
            if level not in totals:
                continue
            cache_type = (index / "type").read_text().strip().lower()
            shared = (index / "shared_cpu_list").read_text().strip()
            size = _cache_size_bytes((index / "size").read_text())
        except (OSError, ValueError):
            continue
        identity = (level, cache_type, shared)
        if identity not in seen:
            seen.add(identity)
            totals[level] += size
    return totals if seen else None

def _collect_frequency_limits(root=Path("/sys/devices/system/cpu/cpufreq")):
    minimums, maximums = [], []
    for policy in root.glob("policy*"):
        for filename, target in (("cpuinfo_min_freq", minimums), ("cpuinfo_max_freq", maximums)):
            try:
                value = int((policy / filename).read_text().strip())
                if value > 0:
                    target.append(value / 1000.0)
            except (OSError, ValueError):
                pass
    return (
        round(min(minimums), 1) if minimums else None,
        round(max(maximums), 1) if maximums else None,
    )

def _collect_topology(root=Path("/sys/devices/system/cpu")):
    core_pairs, package_ids = set(), set()
    for cpu_dir in root.glob("cpu[0-9]*"):
        topology = cpu_dir / "topology"
        try:
            package = int((topology / "physical_package_id").read_text().strip())
            core = int((topology / "core_id").read_text().strip())
            package_ids.add(package)
            core_pairs.add((package, core))
        except (OSError, ValueError):
            continue
    return len(core_pairs) or None, len(package_ids) or None

def collect_static(settings):
    records = _read_cpuinfo()
    first = records[0] if records else {}
    name = next((first.get(key) for key in ("model name", "Hardware", "Processor", "Model")
                 if first.get(key)), None)
    vendor = first.get("vendor_id") or first.get("CPU implementer")
    physical_ids = _integer_field(records, "physical id")
    core_pairs = set()
    for record in records:
        try:
            core_pairs.add((int(record.get("physical id", 0)), int(record["core id"])))
        except (KeyError, TypeError, ValueError):
            pass
    cpu_root = Path("/sys/devices/system/cpu")
    logical_count = len(records) or len(list(cpu_root.glob("cpu[0-9]*")))
    topology_cores, topology_sockets = _collect_topology(cpu_root)
    physical_count = topology_cores or len(core_pairs) or None
    socket_count = topology_sockets or len(physical_ids) or (len({p for p, _ in core_pairs}) or None)
    cache = _collect_cache_totals(cpu_root)
    min_mhz, max_mhz = _collect_frequency_limits()
    return {
        "cpu.name": metric(name, "text"),
        "cpu.vendor": metric(vendor, "text"),
        "cpu.architecture": metric(platform.machine() or None, "text"),
        "cpu.logical_cores": metric(logical_count, "count"),
        "cpu.physical_cores": metric(physical_count, "count"),
        "cpu.sockets": metric(socket_count, "count"),
        "cpu.family": metric(first.get("cpu family"), "text"),
        "cpu.model": metric(first.get("model"), "text"),
        "cpu.stepping": metric(first.get("stepping"), "text"),
        "cpu.microcode": metric(first.get("microcode"), "text"),
        "cpu.cache_l1_bytes": metric(cache[1] if cache else None, "bytes"),
        "cpu.cache_l2_bytes": metric(cache[2] if cache else None, "bytes"),
        "cpu.cache_l3_bytes": metric(cache[3] if cache else None, "bytes"),
        "cpu.frequency_min_mhz": metric(min_mhz, "MHz"),
        "cpu.frequency_max_mhz": metric(max_mhz, "MHz"),
    }

def _cpu_counters():
    fields = Path("/proc/stat").read_text().splitlines()[0].split()
    if not fields or fields[0] != "cpu":
        raise RuntimeError("aggregate CPU counters unavailable")
    values = [int(value) for value in fields[1:]]
    if len(values) < 4:
        raise RuntimeError("incomplete aggregate CPU counters")
    return sum(values[:8]), values[3] + (values[4] if len(values) > 4 else 0)

def _collect_utilization(sample_ms):
    before = _cpu_counters()
    time.sleep(max(25, min(int(sample_ms), 1000)) / 1000.0)
    after = _cpu_counters()
    total = after[0] - before[0]
    idle = after[1] - before[1]
    if total <= 0:
        return None
    return round(max(0.0, min(100.0, 100.0 * (1.0 - idle / total))), 1)

def _collect_current_frequency(root=Path("/sys/devices/system/cpu/cpufreq")):
    values = []
    for policy in root.glob("policy*"):
        try:
            value = int((policy / "scaling_cur_freq").read_text().strip())
            if value > 0:
                values.append(value / 1000.0)
        except (OSError, ValueError):
            continue
    if not values:
        # Some drivers expose per-CPU cpufreq directories instead of policies.
        for cpu_dir in Path("/sys/devices/system/cpu").glob("cpu[0-9]*"):
            try:
                value = int((cpu_dir / "cpufreq/scaling_cur_freq").read_text().strip())
                if value > 0:
                    values.append(value / 1000.0)
            except (OSError, ValueError):
                continue
    return round(statistics.mean(values), 1) if values else None

def _read_sensor_snapshot(timeout_ms):
    return read_sensor_snapshot({"timeout_ms": timeout_ms})


def _flatten_sensor_snapshot(data):
    return flatten_readings(data)


def _power_watts(first_value, second_value, power_config, elapsed, sample_error=None):
    """Convert a sampled power source to watts.

    Instantaneous wattage sensors need one reading. Energy counters need two
    readings separated by the configured sampling window.
    """
    sensor_id = power_config["sensor"]
    sensor_type = power_config["sensor-type"]
    unit = power_config["unit"]
    status = {
        "sensor": sensor_id,
        "sensor_type": sensor_type,
        "unit": unit,
        "available": second_value is not None,
        "error": None,
    }

    if sample_error:
        status["calculation_status"] = "unavailable"
        status["error"] = sample_error
        return None, status

    if sensor_type == "wattage":
        if second_value is None:
            status["calculation_status"] = "unavailable"
            status["error"] = "configured wattage sensor was not present in the lm-sensors snapshot"
            return None, status
        watts = second_value * POWER_TO_WATTS[unit]
        if not math.isfinite(watts):
            status["calculation_status"] = "invalid_reading"
            status["error"] = "converted wattage is not finite"
            return None, status
        status["calculation_status"] = "direct"
        return round(watts, 2), status

    if first_value is None or second_value is None:
        status["calculation_status"] = "unavailable"
        status["error"] = (
            "first energy sample was unavailable" if first_value is None
            else "second energy sample was unavailable"
        )
        return None, status

    if not isinstance(elapsed, (int, float)) or isinstance(elapsed, bool) or elapsed <= 0:
        status["calculation_status"] = "invalid_interval"
        status["error"] = "energy sample interval must be positive"
        return None, status

    status["sample_interval_ms"] = round(elapsed * 1000.0, 3)
    delta = second_value - first_value
    if delta < 0:
        status["calculation_status"] = "counter_reset"
        status["error"] = "energy counter decreased between samples"
        return None, status

    watts = (delta * ENERGY_TO_JOULES[unit]) / elapsed
    if not math.isfinite(watts):
        status["calculation_status"] = "invalid_reading"
        status["error"] = "calculated wattage is not finite"
        return None, status
    status["calculation_status"] = "calculated"
    return round(watts, 2), status


def _collect_configured_sensor_metrics(configured, settings):
    """Collect configured CPU sensor metrics independently of CPU utilization."""
    result = {}
    status = {}
    timeout_ms = settings["timeout_ms"]
    power_config = configured.get("power")
    energy_power = (
        isinstance(power_config, dict)
        and power_config.get("sensor-type") == "energy"
    )

    first_readings = {}
    first_sample_time = None
    first_error = None
    try:
        first_readings = _flatten_sensor_snapshot(_read_sensor_snapshot(timeout_ms))
        first_sample_time = time.monotonic()
    except Exception as exc:
        first_error = f"{type(exc).__name__}: {exc}"

    second_readings = first_readings
    second_sample_time = first_sample_time
    second_error = None

    # Only cumulative energy sources need a second snapshot and sampling delay.
    # Instantaneous wattage sources use the first snapshot directly.
    if energy_power and first_error is None:
        sample_ms = max(25, min(int(settings.get("cpu_power_sample_ms", 500)), 1000))
        time.sleep(sample_ms / 1000.0)
        try:
            second_readings = _flatten_sensor_snapshot(_read_sensor_snapshot(timeout_ms))
            second_sample_time = time.monotonic()
        except Exception as exc:
            second_error = f"{type(exc).__name__}: {exc}"

    # Prefer the freshest successful snapshot. Preserve the first snapshot for
    # temperature/voltage if the second energy-counter read fails.
    sensor_readings = second_readings if second_error is None else first_readings
    sensor_error = first_error

    for alias, sensor_config in configured.items():
        metric_id, unit = SENSOR_METRICS[alias]
        sensor_id = sensor_config["sensor"] if alias == "power" else sensor_config

        if alias == "power":
            if energy_power:
                first_value = first_readings.get(sensor_id) if first_error is None else None
                second_value = second_readings.get(sensor_id) if second_error is None else None
                sample_error = first_error or second_error
                elapsed = (
                    second_sample_time - first_sample_time
                    if first_sample_time is not None and second_sample_time is not None
                    else None
                )
                watts, power_status = _power_watts(
                    first_value, second_value, sensor_config, elapsed, sample_error
                )
            else:
                value = sensor_readings.get(sensor_id)
                watts, power_status = _power_watts(
                    None, value, sensor_config, 0, sensor_error
                )
            result[metric_id] = metric(watts, unit)
            status[alias] = power_status
        else:
            value = sensor_readings.get(sensor_id)
            error = sensor_error
            if error is None and value is None:
                error = "configured sensor identifier was not present in the lm-sensors snapshot"
            result[metric_id] = metric(round(value, 2) if value is not None else None, unit)
            status[alias] = {
                "sensor": sensor_id,
                "available": value is not None,
                "error": error,
            }

    return result, status


def collect_dynamic(settings):
    result = {
        "cpu.frequency_mhz": metric(_collect_current_frequency(), "MHz"),
    }
    configured = settings.get("cpu_sensors", {})

    if configured:
        # The scheduler already runs this collector in a worker thread. Use two
        # lightweight child threads so the independent utilization and sensor
        # sampling windows overlap rather than adding their delays together.
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="cpu-sampler") as samplers:
            utilization_future = samplers.submit(
                _collect_utilization, settings.get("cpu_utilization_sample_ms", 500)
            )
            sensors_future = samplers.submit(
                _collect_configured_sensor_metrics, configured, settings
            )
            utilization = utilization_future.result()
            sensor_metrics, sensor_status = sensors_future.result()
        result.update(sensor_metrics)
    else:
        utilization = _collect_utilization(settings.get("cpu_utilization_sample_ms", 500))
        sensor_status = {}

    result["cpu.utilization_pct"] = metric(utilization, "%")
    result["cpu.sensor_status"] = metric(sensor_status, "json")
    return result
