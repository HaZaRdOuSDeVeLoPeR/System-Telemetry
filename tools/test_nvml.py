#!/usr/bin/env python3
"""Standalone NVML/sysfs validation harness for System-Telemetry.

Run with the same Python interpreter used by the service:
    python3 tools/test_nvml.py --pretty

This is a diagnostic tool. It does not modify telemetry cache/configuration.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

try:
    import pynvml
except ImportError as exc:
    raise SystemExit("Missing pynvml. Install the nvidia-ml-py Python distribution.") from exc

# Use the exact native v2 probe that production telemetry uses.
ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
	sys.path.insert(0, ROOT)
from helpers import nvml as telemetry_nvml


def timed(fn):
    start = time.perf_counter()
    try:
        value = fn()
        return value, round((time.perf_counter() - start) * 1000, 3), None
    except Exception as exc:
        return None, round((time.perf_counter() - start) * 1000, 3), f"{type(exc).__name__}: {exc}"


def decode(value):
    return value.decode(errors="replace") if isinstance(value, bytes) else value


def safe(fn, fields=()):
    value, duration, error = timed(fn)
    if value is not None and fields:
        value = {field: decode(getattr(value, field, None)) for field in fields}
    return {"value": decode(value), "duration_ms": duration, "error": error}


def hwmon_for_bus(bus_id):
    if not bus_id:
        return {}
    device = Path("/sys/bus/pci/devices") / bus_id.lower()
    result = {}
    for hwmon in sorted((device / "hwmon").glob("hwmon*")):
        try:
            chip = (hwmon / "name").read_text().strip()
        except OSError:
            chip = hwmon.name
        for path in sorted(hwmon.glob("*_*")):
            if not path.name.endswith(("_input", "_label")):
                continue
            try:
                value = path.read_text().strip()
            except OSError:
                continue
            result[f"{chip}.{path.name}"] = value
    return result


def collect_device(index):
    handle = pynvml.nvmlDeviceGetHandleByIndex(index)
    uuid = safe(lambda: pynvml.nvmlDeviceGetUUID(handle))
    pci = safe(lambda: pynvml.nvmlDeviceGetPciInfo(handle), ("domain", "bus", "device", "busId"))
    pci_obj = pynvml.nvmlDeviceGetPciInfo(handle)
    bus_id = decode(getattr(pci_obj, "busId", None))

    def optional(name, *args):
        fn = getattr(pynvml, name, None)
        if fn is None:
            return {"value": None, "duration_ms": 0.0, "error": "function unavailable in pynvml"}
        return safe(lambda: fn(handle, *args))

    temperatures = {}
    for label, constant in (("gpu", "NVML_TEMPERATURE_GPU"), ("memory", "NVML_TEMPERATURE_MEMORY")):
        sensor = getattr(pynvml, constant, None)
        temperatures[label] = optional("nvmlDeviceGetTemperature", sensor) if sensor is not None else {
            "value": None, "duration_ms": 0.0, "error": "sensor constant unavailable"}

    utilization = optional("nvmlDeviceGetUtilizationRates")
    if utilization["value"] is not None:
        utilization["value"] = {field: getattr(utilization["value"], field, None) for field in ("gpu", "memory")}
    memory = optional("nvmlDeviceGetMemoryInfo")
    if memory["value"] is not None:
        memory["value"] = {
            field: getattr(memory["value"], field, None)
            for field in ("total", "used", "free", "reserved")
        }

    def memory_variant(function_name, version=None):
        fn = getattr(pynvml, function_name, None)
        if fn is None:
            return {"value": None, "duration_ms": 0.0, "error": "function unavailable"}
        if version is None:
            return safe(lambda: fn(handle))
        try:
            return safe(lambda: fn(handle, version=version))
        except Exception as exc:
            return {"value": None, "duration_ms": 0.0, "error": f"{type(exc).__name__}: {exc}"}

    memory_variants = {
        "nvmlDeviceGetMemoryInfo": memory,
        "nvmlDeviceGetMemoryInfo_version_1": memory_variant("nvmlDeviceGetMemoryInfo", 1),
        "nvmlDeviceGetMemoryInfo_version_2": memory_variant("nvmlDeviceGetMemoryInfo", 2),
        "nvmlDeviceGetMemoryInfo_v2": memory_variant("nvmlDeviceGetMemoryInfo_v2"),
    }
    native_memory_v2, native_memory_v2_ms, native_memory_v2_error = timed(
        lambda: telemetry_nvml._memory_info_v2(handle)
    )
    native_memory_v2 = {
        "value": native_memory_v2,
        "duration_ms": native_memory_v2_ms,
        "error": native_memory_v2_error,
    }
    for item in memory_variants.values():
        if item.get("value") is not None and not isinstance(item["value"], dict):
            item["value"] = {
                field: getattr(item["value"], field, None)
                for field in ("total", "used", "free", "reserved")
            }
        memory_value = item.get("value")
        if isinstance(memory_value, dict) and isinstance(memory_value.get("reserved"), int):
            used = memory_value.get("used")
            if isinstance(used, int):
                memory_value["used_plus_reserved"] = used + memory_value["reserved"]

    nvidia_smi = {"value": "", "error": ""}
    try:
        proc = subprocess.run(
            ["nvidia-smi", f"--id={uuid['value']}", 
             "--query-gpu=memory.total,memory.used,memory.free",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=2, check=False,
        )
        if proc.returncode == 0:
            nvidia_smi["value"] = proc.stdout.strip()
        else:
            nvidia_smi["error"] = f"nvidia-smi exited {proc.returncode}: {proc.stderr.strip()}"
    except (OSError, subprocess.TimeoutExpired) as exc:
        nvidia_smi["error"] = f"{type(exc).__name__}: {exc}"
    clocks = {}
    for label, constant in (("graphics", "NVML_CLOCK_GRAPHICS"), ("sm", "NVML_CLOCK_SM"),
                            ("memory", "NVML_CLOCK_MEM"), ("video", "NVML_CLOCK_VIDEO")):
        clock = getattr(pynvml, constant, None)
        clocks[label] = optional("nvmlDeviceGetClockInfo", clock) if clock is not None else {
            "value": None, "duration_ms": 0.0, "error": "clock domain unavailable"}

    power = optional("nvmlDeviceGetPowerUsage")
    energy = optional("nvmlDeviceGetTotalEnergyConsumption")
    fan = optional("nvmlDeviceGetFanSpeed")
    native_fan_rpm, native_fan_rpm_ms, native_fan_rpm_error = timed(
        lambda: telemetry_nvml.fan_speed_rpm(handle, 0)
    )
    performance = optional("nvmlDeviceGetPerformanceState")
    encoder = optional("nvmlDeviceGetEncoderUtilization")
    decoder = optional("nvmlDeviceGetDecoderUtilization")
    native_encoder, native_encoder_ms, native_encoder_error = timed(
        lambda: telemetry_nvml._encoder_decoder_native(handle, "Encoder")
    )
    native_decoder, native_decoder_ms, native_decoder_error = timed(
        lambda: telemetry_nvml._encoder_decoder_native(handle, "Decoder")
    )
    power_constraints, power_constraints_ms, power_constraints_error = timed(
        lambda: telemetry_nvml.power_limit_constraints(handle)
    )
    pcie = {}
    for label, constant in (("rx", "NVML_PCIE_UTIL_RX_BYTES"), ("tx", "NVML_PCIE_UTIL_TX_BYTES")):
        counter = getattr(pynvml, constant, None)
        pcie[label] = optional("nvmlDeviceGetPcieThroughput", counter) if counter is not None else {
            "value": None, "duration_ms": 0.0, "error": "counter unavailable"}

    static_names = (
        "nvmlDeviceGetName", "nvmlDeviceGetVbiosVersion", "nvmlDeviceGetArchitecture",
        "nvmlDeviceGetPowerManagementLimit", "nvmlDeviceGetPowerManagementDefaultLimit",
        "nvmlDeviceGetPowerManagementLimitConstraints", "nvmlDeviceGetMaxPcieLinkGeneration",
        "nvmlDeviceGetMaxPcieLinkWidth", "nvmlDeviceGetCurrPcieLinkGeneration",
        "nvmlDeviceGetCurrPcieLinkWidth", "nvmlDeviceGetEccMode",
        "nvmlDeviceGetTemperatureThreshold",
    )
    static = {}
    for name in static_names:
        fn = getattr(pynvml, name, None)
        if fn is None:
            static[name] = {"value": None, "duration_ms": 0.0, "error": "function unavailable"}
        elif name == "nvmlDeviceGetTemperatureThreshold":
            threshold = getattr(pynvml, "NVML_TEMPERATURE_THRESHOLD_SLOWDOWN", None)
            static[name] = optional(name, threshold) if threshold is not None else {
                "value": None, "duration_ms": 0.0, "error": "threshold constant unavailable"}
        else:
            static[name] = safe(lambda fn=fn: fn(handle))

    return {
        "index": index, "uuid": uuid, "pci": pci, "pci_bus_id": bus_id,
        "static": static,
        "power_limit_constraints_native": {
            "value": power_constraints, "duration_ms": power_constraints_ms,
            "error": power_constraints_error,
        },
        "encoder_utilization_native": {
            "value": native_encoder, "duration_ms": native_encoder_ms,
            "error": native_encoder_error,
        },
        "decoder_utilization_native": {
            "value": native_decoder, "duration_ms": native_decoder_ms,
            "error": native_decoder_error,
        },
        "fan_rpm_native": {
            "value": native_fan_rpm, "duration_ms": native_fan_rpm_ms,
            "error": native_fan_rpm_error,
        },
        "temperature": temperatures, "utilization": utilization,
        "memory": memory, "memory_variants": memory_variants,
        "native_memory_v2": native_memory_v2, "nvidia_smi_memory": nvidia_smi,
        "clocks_mhz": clocks, "power_mw": power,
        "total_energy_mj": energy, "fan_percent": fan,
        "performance_state": performance, "encoder_utilization": encoder,
        "decoder_utilization": decoder, "pcie_throughput_kib_s": pcie,
        "sysfs_hwmon": hwmon_for_bus(bus_id),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pretty", action="store_true", help="pretty-print JSON")
    args = parser.parse_args()
    started = time.perf_counter()
    initialized = False
    try:
        init, init_ms, init_error = timed(pynvml.nvmlInit)
        if init_error:
            raise RuntimeError(init_error)
        initialized = True
        version = safe(pynvml.nvmlSystemGetNVMLVersion)
        driver = safe(pynvml.nvmlSystemGetDriverVersion)
        count = safe(pynvml.nvmlDeviceGetCount)
        devices = [collect_device(i) for i in range(count["value"] or 0)]
        report = {"nvml_version": version, "driver_version": driver,
                  "device_count": count, "devices": devices,
                  "initialization_duration_ms": init_ms,
                  "total_duration_ms": round((time.perf_counter() - started) * 1000, 3)}
    except Exception as exc:
        report = {"error": f"{type(exc).__name__}: {exc}",
                  "total_duration_ms": round((time.perf_counter() - started) * 1000, 3)}
    finally:
        if initialized:
            try:
                pynvml.nvmlShutdown()
            except Exception:
                pass
    print(json.dumps(report, indent=2 if args.pretty else None, default=str))
    return 0 if "error" not in report else 1


if __name__ == "__main__":
    raise SystemExit(main())
