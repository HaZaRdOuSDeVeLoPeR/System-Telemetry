from __future__ import annotations
import atexit
import re
import time
import threading
from pathlib import Path
from typing import Any
from core.models import Metric
from core.metrics import _slug, _unit, _metric
from core.registry import register
from core.hwmon import HwmonReader, read_text
from core.discovery import PathDiscoveryCache

def parse_cpuinfo(path: Path) -> dict[str, str]:
    text = read_text(path)
    if not text:
        return {}
    result: dict[str, str] = {}
    aliases = {"vendor_id": "vendor_id", "model name": "model_name", "cpu family": "cpu_family",
               "model": "model", "stepping": "stepping", "microcode": "microcode"}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, value = (part.strip() for part in line.split(":", 1))
        if key in aliases and aliases[key] not in result:
            result[aliases[key]] = value
    return result

def parse_size(value: str | None) -> int | None:
    if not value:
        return None
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMG]?)\s*", value, re.I)
    if not match:
        return None
    factor = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3}[match.group(2).upper()]
    return int(float(match.group(1)) * factor)

def cpu_list_count(value: str) -> int:
    count = 0
    for item in value.split(","):
        if not item:
            continue
        if "-" in item:
            first, last = (int(part) for part in item.split("-", 1))
            count += max(0, last - first + 1)
        else:
            count += 1
    return count

class CPUCollector(HwmonReader):
    def __init__(self, sys_root: Path, proc_root: Path):
        super().__init__(sys_root)
        self.proc_root = proc_root
        self.previous_energy: dict[str, tuple[float, float]] = {}
        # Keep only the cumulative counters needed for user, system, and total
        # utilization. Other /proc/stat categories contribute to the denominator
        # but are not exposed or individually calculated.
        self.previous_cpu_stats: dict[str, tuple[int, int, int, int, int]] = {}
        self.discovery_cache = PathDiscoveryCache()




    def cache_fields(self) -> dict[str, int]:
        base = self.sys_root / "devices/system/cpu/cpu0/cache"
        found: dict[str, int] = {}
        for idx in base.glob("index*"):
            level, kind = read_text(idx / "level"), read_text(idx / "type")
            size = parse_size(read_text(idx / "size"))
            if not level or not kind or size is None:
                continue
            if level == "1" and kind == "Data": found["l1_data_bytes"] = size
            elif level == "1" and kind == "Instruction": found["l1_instruction_bytes"] = size
            elif level == "2": found["l2_bytes"] = size
            elif level == "3": found["l3_bytes"] = size
        return found

    def topology_fields(self) -> dict[str, int | str]:
        cpu_root = self.sys_root / "devices/system/cpu"
        online = read_text(cpu_root / "online") or ""
        cpus = list(cpu_root.glob("cpu[0-9]*"))
        physical_ids: set[tuple[str, str]] = set()
        for cpu in cpus:
            package = read_text(cpu / "topology/physical_package_id") or "0"
            core = read_text(cpu / "topology/core_id") or cpu.name[3:]
            physical_ids.add((package, core))
        return {"online_cpus": online, "online_cpu_count": cpu_list_count(online),
                "logical_cpus": len(cpus), "physical_cores": len(physical_ids)}

    def cpufreq_fields(self, wanted: set[str]) -> list[tuple[str, dict[str, float]]]:
        results = []
        root = self.sys_root / "devices/system/cpu/cpufreq"
        policies = self.discovery_cache.get(
            "cpufreq_policies",
            lambda: sorted(
                (path for path in root.glob("policy*") if path.is_dir()),
                key=lambda path: int(re.sub(r"\D", "", path.name) or 0),
            ),
        )
        for policy in policies:
            related = read_text(policy / "related_cpus") or "unknown"
            cpu_id = related.split()[0]
            fields: dict[str, float] = {}
            sources = {"current_mhz": "scaling_cur_freq", "minimum_mhz": "scaling_min_freq", "maximum_mhz": "scaling_max_freq"}
            for target in wanted:
                raw = self.read_text(policy / sources[target])
                if raw is not None:
                    try:
                        fields[target] = float(raw) / 1000.0
                    except ValueError:
                        pass
            if fields:
                results.append((cpu_id, fields))
        return results

    def cpu_usage(self, wanted: set[str] | None = None) -> list[tuple[str, dict[str, Any], dict[str, str] | None]]:
        text = self.read_text(self.proc_root / "stat")
        if not text:
            return []
        requested = wanted if wanted is not None else {"usage_user", "usage_system", "usage_total"}
        requested = requested & {"usage_user", "usage_system", "usage_total"}
        if not requested:
            return []

        output = []
        for line in text.splitlines():
            parts = line.split()
            if not parts or not re.fullmatch(r"cpu(?:\d+)?", parts[0]) or len(parts) < 9:
                continue
            try:
                # The first eight counters form Linux's aggregate CPU-time
                # denominator. Guest time is a subset of user time and must be
                # subtracted to avoid double counting user execution.
                counters = [int(value) for value in parts[1:9]]
                guest = int(parts[9]) if len(parts) > 9 else 0
            except ValueError:
                continue

            total = sum(counters)
            user = counters[0]
            system = counters[2]
            idle = counters[3]
            name = parts[0]
            current = (total, user, system, idle, guest)
            previous = self.previous_cpu_stats.get(name)
            self.previous_cpu_stats[name] = current
            if previous is None:
                continue

            delta_total = total - previous[0]
            if delta_total <= 0:
                continue

            fields: dict[str, float] = {}
            scale = 100.0 / delta_total
            if "usage_user" in requested:
                delta_user = max(0, user - previous[1])
                delta_guest = max(0, guest - previous[4])
                fields["usage_user"] = round((max(0, delta_user - delta_guest) * scale), 1)
            if "usage_system" in requested:
                fields["usage_system"] = round((max(0, system - previous[2]) * scale), 1)
            if "usage_total" in requested:
                delta_idle = max(0, idle - previous[3])
                fields["usage_total"] = round((max(0.0, min(100.0, 100.0 - delta_idle * scale))), 1)

            tags = {"cpu": name[3:]} if name != "cpu" else {"cpu": "cpu-total"}
            if fields:
                output.append(("cpu", fields, tags))
        return output

    def collect_metric(self, metric: dict[str, Any]) -> list[tuple[str, dict[str, Any], dict[str, str] | None]]:
        name, source = metric["name"], metric["source"]
        if source == "derived":
            return []
        if source == "procfs" and name == "cpu_identity":
            values = parse_cpuinfo(self.proc_root / "cpuinfo")
            # Prometheus samples are numeric; expose string identity attributes
            # as labels on a single *_info gauge instead of string fields, which
            # the Prometheus output cannot represent as samples.
            tags = {key: values[key] for key in metric.get("fields", []) if key in values}
            return [(name, {"info": 1}, tags)] if tags else []
        if source == "procfs" and name == "cpu_usage":
            return self.cpu_usage(set(metric.get("fields", [])))
        if source == "sysfs" and name == "cpu_topology":
            return [(name, self.topology_fields(), None)]
        if source == "sysfs" and name == "cpu_cache":
            return [(name, self.cache_fields(), None)]
        if source == "cpufreq":
            wanted = set(metric.get("fields", []))
            return [(name, {k: v for k, v in fields.items() if k in wanted}, {"cpu": cpu_id})
                    for cpu_id, fields in self.cpufreq_fields(wanted)]
        if source == "availability":
            status = {f"{chip}_available": self.discover_chip(chip) is not None for chip in metric.get("chips", [])}
            return [(name, status, None)]
        if source == "hwmon" and name in ("cpu_temperature", "cpu_voltage"):
            values = {}
            for sensor in metric.get("sensors", []):
                value = self.hwmon_value(sensor["chip"], sensor["label"])
                if value is not None:
                    values[sensor["field"]] = value * float(sensor.get("scale", 1.0))
            return [(name, values, None)]
        if source == "hwmon" and name == "cpu_energy":
            energy_values: dict[str, float] = {}
            power_values: dict[str, float] = {}
            now = time.monotonic()
            chip = metric["chip"]
            available = self.discover_chip(chip) is not None
            output: list[tuple[str, dict[str, Any], dict[str, str] | None]] = [
                ("cpu_sensor_status", {f"{metric.get('source_status_chip', chip)}_available": available}, None)
            ]
            if not available:
                return output
            for sensor in metric.get("sensors", []):
                raw = self.hwmon_value(chip, sensor["label"])
                if raw is None:
                    continue
                joules = raw * float(metric.get("unit_scale", 1.0))
                field = sensor["field"]
                energy_values[field] = joules
                previous = self.previous_energy.get(field)
                if previous:
                    old_j, old_t = previous
                    elapsed = now - old_t
                    if elapsed > 0 and joules >= old_j:
                        power_values[field.replace("_j", "_average_w")] = (joules - old_j) / elapsed
                self.previous_energy[field] = (joules, now)
            output.append(("cpu_energy", energy_values, None))
            output.append(("cpu_power", power_values, None))
            return output
        return []


def _flatten_cpu(records: list[tuple[str, dict[str, Any], dict[str, str] | None]]) -> dict[str, Metric]:
    result: dict[str, Metric] = {}
    identity_map = {
        "vendor_id": "vendor", "model_name": "model", "cpu_family": "family",
        "model": "model_id", "stepping": "stepping", "microcode": "microcode",
    }
    for measurement, fields, tags in records:
        tags = tags or {}
        if measurement == "cpu_identity":
            for key, value in tags.items():
                _metric(result, f"cpu.{identity_map.get(key, _slug(key))}", value, "procfs")
            continue
        if measurement == "cpu":
            cpu = "cpu_total" if tags.get("cpu") == "cpu-total" else f"cpu{_slug(tags.get('cpu', 'unknown'))}"
            for field, value in fields.items():
                _metric(result, f"cpu.{cpu}.{field}_pct", value, "procfs")
            continue
        if measurement in ("cpu_frequency", "cpu_frequency_limits"):
            cpu = f"cpu{_slug(tags.get('cpu', 'all'))}"
            for field, value in fields.items():
                _metric(result, f"cpu.{cpu}.frequency_{field}", value, "sysfs")
            continue
        if measurement in ("cpu_energy", "cpu_power"):
            group = "energy" if measurement == "cpu_energy" else "power"
            for field, value in fields.items():
                _metric(result, f"cpu.{group}.{field}", value, "hwmon-energy-counter" if group == "power" else "hwmon")
            continue
        if measurement == "cpu_temperature":
            for field, value in fields.items():
                _metric(result, f"cpu.temperature.{field}", value, "hwmon")
            continue
        if measurement == "cpu_voltage":
            for field, value in fields.items():
                _metric(result, f"cpu.voltage.{field}", value, "hwmon")
            continue
        if measurement == "cpu_sensor_status":
            for field, value in fields.items():
                _metric(result, f"cpu.sensor_status.{field}", value, "hwmon")
            continue
        group = {"cpu_topology": "topology", "cpu_cache": "cache"}.get(
            measurement, _slug(measurement.removeprefix("cpu_"))
        )
        for field, value in fields.items():
            _metric(result, f"cpu.{group}.{field}", value, "sysfs")

    if "cpu.temperature.package_c" in result:
        result["cpu.temperature_c"] = result["cpu.temperature.package_c"]
    if "cpu.voltage.vcore_v" in result:
        result["cpu.voltage_v"] = result["cpu.voltage.vcore_v"]
    if "cpu.power.socket_average_w" in result:
        result["cpu.power_w"] = result["cpu.power.socket_average_w"]
    if "cpu.cpu_total.usage_total_pct" in result:
        result["cpu.utilization_pct"] = result["cpu.cpu_total.usage_total_pct"]
    frequencies: Any = [m.value for k, m in result.items() if re.fullmatch(r"cpu\.cpu[0-9]+\.frequency_current_mhz", k)]
    if frequencies:
        result["cpu.frequency_mhz"] = Metric(round(sum(frequencies) / len(frequencies), 3), "MHz", "sysfs")
    minimums: Any = [m.value for k, m in result.items() if re.fullmatch(r"cpu\.cpu[0-9]+\.frequency_minimum_mhz", k)]
    maximums: Any = [m.value for k, m in result.items() if re.fullmatch(r"cpu\.cpu[0-9]+\.frequency_maximum_mhz", k)]
    if minimums:
        result["cpu.frequency_min_mhz"] = Metric(min(minimums), "MHz", "sysfs")
    if maximums:
        result["cpu.frequency_max_mhz"] = Metric(max(maximums), "MHz", "sysfs")
    return result

_STATE: dict[tuple[str, str], CPUCollector] = {}
_STATE_LOCK = threading.Lock()

@register("cpu.collect_metric")
def collect_cpu_metric(settings: dict[str, Any]) -> dict[str, Metric]:
    metric = settings.get("metric")
    if not isinstance(metric, dict):
        raise ValueError("settings.metric must be an object")
    sys_root = Path(settings.get("sys_root", "/sys"))
    proc_root = Path(settings.get("proc_root", "/proc"))
    key = (str(sys_root), str(proc_root))
    with _STATE_LOCK:
        collector = _STATE.get(key)
        if collector is None:
            collector = _STATE[key] = CPUCollector(sys_root, proc_root)
    return _flatten_cpu(collector.collect_metric(metric))


def _shutdown() -> None:
    with _STATE_LOCK:
        for collector in _STATE.values():
            collector.close()
        _STATE.clear()


atexit.register(_shutdown)
