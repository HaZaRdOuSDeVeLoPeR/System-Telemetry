"""NVIDIA GPU telemetry collected directly through NVML and Linux sysfs."""
from __future__ import annotations

import math
from typing import Any

import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
	sys.path.insert(0, ROOT)

from helpers import nvml, lact
from helpers.common import metric

MIB = 1024.0 * 1024.0


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


def _text(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def _mib(value):
    return round(value / MIB, 2) if _number(value) is not None else None


def _sysfs_device(bus_id: str | None) -> Path | None:
    if not bus_id:
        return None
    path = Path("/sys/bus/pci/devices") / bus_id.lower()
    return path if path.exists() else None


def _read_int(path: Path):
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def _hwmon_readings(bus_id: str | None) -> dict[str, Any]:
    """Read supplementary hwmon values, retaining kernel-provided labels."""
    device = _sysfs_device(bus_id)
    if device is None:
        return {}
    result: dict[str, Any] = {}
    for hwmon in sorted((device / "hwmon").glob("hwmon*")):
        try:
            chip = (hwmon / "name").read_text().strip()
        except OSError:
            chip = hwmon.name
        for input_path in sorted(hwmon.glob("temp*_input")):
            stem = input_path.name.removesuffix("_input")
            value = _read_int(input_path)
            if value is not None:
                try:
                    label = (hwmon / f"{stem}_label").read_text().strip()
                except OSError:
                    label = stem
                result[f"{chip}.{label or stem}"] = {"value": value / 1000.0, "unit": "°C"}
        for fan_path in sorted(hwmon.glob("fan*_input")):
            value = _read_int(fan_path)
            if value is not None:
                result[f"{chip}.{fan_path.stem}"] = {"value": value, "unit": "RPM"}
        for power_path in sorted(hwmon.glob("power*_average")):
            value = _read_int(power_path)
            if value is not None:
                result[f"{chip}.{power_path.stem}"] = {"value": value / 1_000_000.0, "unit": "W"}
    return result


def _device_records():
    return nvml.devices()


def _hwmon_temperature(hwmon: dict[str, Any], tokens: tuple[str, ...]):
    for key, item in hwmon.items():
        if item.get("unit") == "°C" and any(token in key.lower() for token in tokens):
            return item.get("value")
    return None


def collect_dynamic(settings):
    records = _device_records()
    primary = nvml.primary_device(records)
    handle = primary["handle"] if primary else None

    configured_sensors = settings.get("gpu_sensors", {})
    bus_id = primary.get("pci_bus_id") if primary else None

    temp = nvml.temperature(handle) if handle is not None else None
    mem_temp = nvml.temperature(handle, "NVML_TEMPERATURE_MEMORY") if handle is not None else None
    hotspot_temp = (
        nvml.temperature(handle, "NVML_TEMPERATURE_GPU_MAX")
        if handle is not None and "hotspot" in configured_sensors else None
    )
    temp_source = "nvml" if temp is not None else None
    memory_source = "nvml" if mem_temp is not None else None
    hotspot_source = "nvml" if hotspot_temp is not None else None

    gpu_util, mem_util = nvml.utilization(handle) if handle is not None else (None, None)
    memory = nvml.memory_info(handle) if handle is not None else None
    clocks = nvml.clocks(handle) if handle is not None else {}

    power_w = energy_j = power_limit_w = None
    power_mw = nvml.query(handle, "nvmlDeviceGetPowerUsage") if handle is not None else None
    if power_mw is not None:
        power_w = power_mw / 1000.0

    energy_mj = nvml.query(handle, "nvmlDeviceGetTotalEnergyConsumption") if handle is not None else None
    if energy_mj is not None:
        energy_j = energy_mj / 1000.0

    fan_pct = nvml.query(handle, "nvmlDeviceGetFanSpeed") if handle is not None else None
    fan_rpm = nvml.fan_speed_rpm(handle, 0) if handle is not None else None
    perf = nvml.query(handle, "nvmlDeviceGetPerformanceState") if handle is not None else None

    power_limit_mw = nvml.query(handle, "nvmlDeviceGetEnforcedPowerLimit") if handle is not None else None
    if power_limit_mw is not None:
        power_limit_w = power_limit_mw / 1000.0

    if power_limit_mw is None and handle is not None:
        power_limit_mw = nvml.query(handle, "nvmlDeviceGetPowerManagementLimit")
    enc = nvml.encoder_decoder_utilization(handle, "Encoder") if handle is not None else None
    dec = nvml.encoder_decoder_utilization(handle, "Decoder") if handle is not None else None
    rx, tx = nvml.pcie_throughput(handle) if handle is not None else (None, None)
    throttling = nvml.throttle_reasons(handle) if handle is not None else None
    pcie_generation = nvml.query(handle, "nvmlDeviceGetCurrPcieLinkGeneration") if handle is not None else None
    pcie_width = nvml.query(handle, "nvmlDeviceGetCurrPcieLinkWidth") if handle is not None else None

    hwmon = _hwmon_readings(bus_id)
    if temp is None:
        temp = _hwmon_temperature(hwmon, ("gpu", "edge"))
        temp_source = "sysfs" if temp is not None else None
    if mem_temp is None:
        mem_temp = _hwmon_temperature(hwmon, ("memory", "vram"))
        memory_source = "sysfs" if mem_temp is not None else None
    if hotspot_temp is None and "hotspot" in configured_sensors:
        hotspot_temp = _hwmon_temperature(hwmon, ("hotspot",))
        hotspot_source = "sysfs" if hotspot_temp is not None else None

    lact_values, lact_voltage, lact_status = ({}, None, {})
    voltage_sensor = configured_sensors.get("voltage")
    voltage_configured = voltage_sensor is not None
    if configured_sensors:
        # NVML/sysfs remain authoritative. Query LACT only for configured
        # sensors that are still missing after those primary sources.
        lact_configured = {}
        if "hotspot" in configured_sensors and hotspot_temp is None:
            lact_configured["hotspot"] = configured_sensors["hotspot"]
        if "memory" in configured_sensors and mem_temp is None:
            lact_configured["memory"] = configured_sensors["memory"]
        if lact_configured or voltage_configured:
            lact_values, lact_voltage, lact_status = lact.read_gpu_sensors(
                bus_id, lact_configured, voltage_sensor,
                settings.get("lact_socket", lact.DEFAULT_SOCKET),
                settings.get("lact_timeout_ms", 250),
            )

        # Report the selected source for every configured sensor, including
        # cases where NVML/sysfs succeeded and LACT was correctly skipped.
        for alias, source, value in (
            ("hotspot", hotspot_source, hotspot_temp),
            ("memory", memory_source, mem_temp),
        ):
            if alias not in configured_sensors:
                continue
            if source is not None:
                lact_status[alias] = {
                    "sensor": configured_sensors[alias],
                    "available": value is not None,
                    "source": source,
                    "error": None,
                }
            else:
                entry = lact_status.setdefault(alias, {
                    "sensor": configured_sensors[alias],
                    "available": False,
                    "error": "temperature unavailable from NVML, sysfs, and LACT",
                })
                if entry.get("available"):
                    entry["source"] = "lact"

    if hotspot_temp is None:
        hotspot_temp = lact_values.get("hotspot")
        hotspot_source = "lact" if hotspot_temp is not None else None
    if mem_temp is None and "memory" in configured_sensors:
        mem_temp = lact_values.get("memory")
        memory_source = "lact" if mem_temp is not None else None
    # Update fallback status after applying the LACT readings.
    for alias, source in (("hotspot", hotspot_source), ("memory", memory_source)):
        if alias in lact_status and source == "lact":
            lact_status[alias]["source"] = "lact"
            lact_status[alias]["available"] = True
            lact_status[alias]["error"] = None

    result = {
        "gpu.temperature_c": metric(temp, "°C"),
        "gpu.memory_temperature_c": metric(mem_temp, "°C"),
        "gpu.utilization_pct": metric(gpu_util, "%"),
        "gpu.vram_used_mib": metric(_mib(memory["used"]) if memory else None, "MiB"),
        "gpu.vram_reserved_mib": metric(_mib(memory["reserved"]) if memory and memory.get("reserved") is not None else None, "MiB"),
        "gpu.vram_free_mib": metric(_mib(memory["free"]) if memory else None, "MiB"),
        "gpu.memory_utilization_pct": metric(mem_util, "%"),
        "gpu.core_clock_mhz": metric(clocks.get("graphics"), "MHz"),
        "gpu.sm_clock_mhz": metric(clocks.get("sm"), "MHz"),
        "gpu.memory_clock_mhz": metric(clocks.get("memory"), "MHz"),
        "gpu.video_clock_mhz": metric(clocks.get("video"), "MHz"),
        "gpu.power_w": metric(power_w, "W"),
        "gpu.energy_j": metric(energy_j, "J"),
        "gpu.power_limit_w": metric(power_limit_w, "W"),
        "gpu.fan_speed_pct": metric(fan_pct, "%"),
        "gpu.fan_speed_rpm": metric(
            fan_rpm if fan_rpm is not None else next(
                (v["value"] for k, v in hwmon.items() if ".fan" in k), None
            ), "RPM"
        ),
        "gpu.performance_state": metric(perf, "index"),
        "gpu.encoder_utilization_pct": metric(enc, "%"),
        "gpu.decoder_utilization_pct": metric(dec, "%"),
        "gpu.pcie_rx_kb_s": metric(rx, "kB/s"),
        "gpu.pcie_tx_kb_s": metric(tx, "kB/s"),
        "gpu.pcie_generation_current": metric(pcie_generation, "generation"),
        "gpu.pcie_width_current": metric(pcie_width, "lanes"),
        "gpu.throttle_reasons": metric(throttling, "json"),
        "gpu.sensors": metric(hwmon, "json"),
    }
    if "hotspot" in configured_sensors:
        result["gpu.hotspot_temperature_c"] = metric(hotspot_temp, "°C")
    if voltage_configured:
        result["gpu.voltage_v"] = metric(lact_voltage, "V")
    if configured_sensors:
        result["gpu.sensor_status"] = metric(lact_status, "json")
    return result


def collect_static(settings):
    records = _device_records()
    primary = nvml.primary_device(records)
    handle = primary["handle"] if primary else None
    memory = nvml.memory_info(handle) if handle is not None else None
    bus_id = primary.get("pci_bus_id") if primary else None

    vbios = nvml.query(handle, "nvmlDeviceGetVbiosVersion") if handle is not None else None
    driver = nvml.call("nvmlSystemGetDriverVersion")
    uuid = primary.get("uuid") if primary else None
    arch = nvml.architecture_name(handle) if handle is not None else None
    power_min = power_max = power_default = None

    if handle is not None:
        limits = nvml.power_limit_constraints(handle)
        if limits is not None:
            power_min, power_max = (value / 1000.0 for value in limits)
        default_limit = nvml.query(handle, "nvmlDeviceGetPowerManagementDefaultLimit")
        if default_limit is not None:
            power_default = default_limit / 1000.0

    return {
        "gpu.name": metric(primary.get("name") if primary else None, "text"),
        "gpu.uuid": metric(uuid, "text"),
        "gpu.pci_bus_id": metric(bus_id, "text"),
        "gpu.driver_version": metric(driver, "text"),
        "gpu.architecture": metric(arch, "text"),
        "gpu.vbios_version": metric(vbios, "text"),
        "gpu.vram_total_mib": metric(_mib(memory["total"]) if memory else None, "MiB"),
        "gpu.power_limit_min_w": metric(power_min, "W"),
        "gpu.power_limit_max_w": metric(power_max, "W"),
        "gpu.power_limit_default_w": metric(power_default, "W"),
        "gpu.pcie": metric(_pci_static(bus_id, handle), "json"),
    }


def _pci_static(bus_id, handle):
    device = _sysfs_device(bus_id)
    result = {"bus_id": bus_id}
    if device is not None:
        for key, filename in (("vendor_id", "vendor"), ("device_id", "device"),
                              ("subsystem_vendor_id", "subsystem_vendor"),
                              ("subsystem_device_id", "subsystem_device"),
                              ("class", "class"), ("numa_node", "numa_node")):
            try:
                value = (device / filename).read_text().strip()
                result[key] = int(value) if key == "numa_node" else value
            except (OSError, ValueError):
                result[key] = None
        try:
            result["kernel_driver"] = (device / "driver").resolve().name
        except OSError:
            result["kernel_driver"] = None
    if handle is not None:
        result["pci_generation_max"] = nvml.query(handle, "nvmlDeviceGetMaxPcieLinkGeneration")
        result["pci_width_max"] = nvml.query(handle, "nvmlDeviceGetMaxPcieLinkWidth")
    return result
