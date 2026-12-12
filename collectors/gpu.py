"""NVIDIA GPU telemetry through NVML, NVAPI, and PCI sysfs."""
from __future__ import annotations

import atexit
import ctypes
import math
import re
import struct
import threading
import time
from pathlib import Path
from typing import Any

from core.discovery import PathDiscoveryCache
from core.hwmon import HwmonReader, read_text
from core.models import Metric
from core.registry import register

try:
    import pynvml  # type: ignore[import-not-found]
except ImportError:  # NVIDIA support is optional on non-NVIDIA systems.
    pynvml = None

MIB = 1024.0 * 1024.0
PCI_BDF_RE = re.compile(r"[0-9a-fA-F]{4,8}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]")


def _finite_number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


def _decode_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode(errors="replace")
    value = value.split("\x00", 1)[0]
    return value.strip() if isinstance(value, str) and value.strip() else None


def _normalize_bus_id(value: Any) -> str | None:
    text = _decode_text(value)
    if text is None:
        return None
    match = re.fullmatch(r"([0-9a-fA-F]{4,8}):([0-9a-fA-F]{2}):([0-9a-fA-F]{2})\.([0-7])", text)
    if not match:
        return text.lower()
    return f"{int(match.group(1), 16):04x}:{match.group(2).lower()}:{match.group(3).lower()}.{match.group(4)}"


def _mib(value: Any) -> float | None:
    number = _finite_number(value)
    return round(number / MIB, 2) if number is not None else None


def _metric_value(result: dict[str, Metric], name: str, value: Any, unit: str, source: str) -> None:
    if isinstance(value, float) and not math.isfinite(value):
        value = None
    result[name] = Metric(value, unit, source)


class _NvmlMemoryV2(ctypes.Structure):
    """ABI layout of nvmlMemory_v2_t from nvml.h."""

    _fields_ = [
        ("version", ctypes.c_uint),
        ("total", ctypes.c_uint64),
        ("reserved", ctypes.c_uint64),
        ("free", ctypes.c_uint64),
        ("used", ctypes.c_uint64),
    ]


_NVML_MEMORY_V2_VERSION = ctypes.sizeof(_NvmlMemoryV2) | (2 << 24)


class _NvmlFanSpeedInfoV1(ctypes.Structure):
    """ABI layout of nvmlFanSpeedInfo_v1_t from nvml.h."""

    _fields_ = [("version", ctypes.c_uint), ("fan", ctypes.c_uint), ("speed", ctypes.c_uint)]


_NVML_FAN_SPEED_INFO_V1_VERSION = ctypes.sizeof(_NvmlFanSpeedInfoV1) | (1 << 24)


class NVMLAccess:
    """Process-wide NVML lifecycle and small direct wrappers for missing APIs."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._initialized = False
        self._initialize_retry_at = 0.0
        self._native_library: Any = None
        self._devices: dict[tuple[int, str | None], tuple[Any, dict[str, Any]]] = {}
        self._device_retry_at: dict[tuple[int, str | None], float] = {}

    def initialize(self) -> bool:
        with self._lock:
            if self._initialized:
                return True
            if pynvml is None or time.monotonic() < self._initialize_retry_at:
                return False
            try:
                pynvml.nvmlInit()
            except Exception:
                self._initialize_retry_at = time.monotonic() + 30.0
                return False
            self._initialized = True
            self._initialize_retry_at = 0.0
            return True

    def shutdown(self) -> None:
        with self._lock:
            if self._initialized and pynvml is not None:
                try:
                    pynvml.nvmlShutdown()
                except Exception:
                    pass
            self._initialized = False
            self._initialize_retry_at = 0.0
            self._devices.clear()
            self._device_retry_at.clear()

    def query(self, handle: Any, function_name: str, *args: Any) -> Any:
        if not self.initialize() or pynvml is None:
            return None
        function = getattr(pynvml, function_name, None)
        if function is None:
            return None
        try:
            return function(handle, *args)
        except Exception:
            return None

    def call(self, function_name: str, *args: Any) -> Any:
        if not self.initialize() or pynvml is None:
            return None
        function = getattr(pynvml, function_name, None)
        if function is None:
            return None
        try:
            return function(*args)
        except Exception:
            return None

    def device(self, index: int = 0, pci_bus_id: str | None = None) -> tuple[Any, dict[str, Any]] | None:
        wanted_bus = _normalize_bus_id(pci_bus_id) if pci_bus_id else None
        key = (index, wanted_bus)
        with self._lock:
            if key in self._devices:
                return self._devices[key]
            if time.monotonic() < self._device_retry_at.get(key, 0.0):
                return None
            if not self.initialize() or pynvml is None:
                self._device_retry_at[key] = time.monotonic() + 30.0
                return None
            try:
                nvml_instance = pynvml
                count = int(pynvml.nvmlDeviceGetCount())
                selected = None
                for device_index in range(count):
                    handle = pynvml.nvmlDeviceGetHandleByIndex(device_index)
                    pci = self._safe(lambda: nvml_instance.nvmlDeviceGetPciInfo(handle))
                    bus_id = _normalize_bus_id(getattr(pci, "busId", None)) if pci is not None else None
                    if wanted_bus is not None:
                        if bus_id == wanted_bus:
                            selected = (device_index, handle, bus_id)
                            break
                    elif device_index == index:
                        selected = (device_index, handle, bus_id)
                        break
                if selected is None:
                    self._device_retry_at[key] = time.monotonic() + 30.0
                    return None
                device_index, handle, bus_id = selected
                name = self._safe(lambda: nvml_instance.nvmlDeviceGetName(handle))
                uuid = self._safe(lambda: nvml_instance.nvmlDeviceGetUUID(handle))
                info = {
                    "index": device_index,
                    "name": _decode_text(name),
                    "uuid": _decode_text(uuid),
                    "pci_bus_id": bus_id,
                }
                self._devices[key] = (handle, info)
                self._device_retry_at.pop(key, None)
                return self._devices[key]
            except Exception:
                self._device_retry_at[key] = time.monotonic() + 30.0
                return None

    @staticmethod
    def _safe(function):
        try:
            return function()
        except Exception:
            return None

    def _native(self):
        with self._lock:
            if self._native_library is None:
                try:
                    self._native_library = ctypes.CDLL("libnvidia-ml.so.1")
                except OSError:
                    return None
            return self._native_library

    @staticmethod
    def _native_handle(handle: Any) -> ctypes.c_void_p:
        try:
            return ctypes.cast(handle, ctypes.c_void_p)
        except (TypeError, ctypes.ArgumentError):
            value = getattr(handle, "value", handle)
            return ctypes.c_void_p(value)

    def memory_info(self, handle: Any) -> dict[str, int | None] | Any:
        """Return VRAM values, preserving NVML v2's separate reserved field."""
        library = self._native()
        if library is not None:
            try:
                function = library.nvmlDeviceGetMemoryInfo_v2
                function.restype = ctypes.c_int
                function.argtypes = [ctypes.c_void_p, ctypes.POINTER(_NvmlMemoryV2)]
                value = _NvmlMemoryV2()
                value.version = _NVML_MEMORY_V2_VERSION
                status = function(self._native_handle(handle), ctypes.byref(value))
                if status == 0 and value.total > 0 and value.free <= value.total and value.used <= value.total:
                    return {
                        "total": int(value.total),
                        "used": int(value.used),
                        "free": int(value.free),
                        "reserved": int(value.reserved),
                    }
            except (OSError, AttributeError, TypeError, ctypes.ArgumentError):
                pass
        # Older driver/binding compatibility: v1 retains total/used/free but
        # cannot provide the separate reserved field.
        value = self.query(handle, "nvmlDeviceGetMemoryInfo")
        if value is None:
            return None
        try:
            return {
                "total": int(value.total),
                "used": int(value.used),
                "free": int(value.free),
                "reserved": None,
            }
        except (AttributeError, TypeError, ValueError):
            return None

    def fan_speed_rpm(self, handle: Any, fan: int = 0) -> int | None:
        library = self._native()
        if library is None:
            return None
        try:
            function = library.nvmlDeviceGetFanSpeedRPM
            function.restype = ctypes.c_int
            function.argtypes = [ctypes.c_void_p, ctypes.POINTER(_NvmlFanSpeedInfoV1)]
            info = _NvmlFanSpeedInfoV1()
            info.version = _NVML_FAN_SPEED_INFO_V1_VERSION
            info.fan = int(fan)
            status = function(self._native_handle(handle), ctypes.byref(info))
            return int(info.speed) if status == 0 else None
        except (OSError, AttributeError, TypeError, ValueError, ctypes.ArgumentError):
            return None

    def power_limit_constraints(self, handle: Any) -> tuple[int, int] | None:
        library = self._native()
        if library is None:
            return None
        try:
            function = library.nvmlDeviceGetPowerManagementLimitConstraints
            function.restype = ctypes.c_int
            function.argtypes = [
                ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint)
            ]
            minimum, maximum = ctypes.c_uint(), ctypes.c_uint()
            status = function(
                self._native_handle(handle), ctypes.byref(minimum), ctypes.byref(maximum)
            )
            return (minimum.value, maximum.value) if status == 0 else None
        except (OSError, AttributeError, TypeError, ctypes.ArgumentError):
            return None

    def encoder_decoder_utilization(self, handle: Any, which: str) -> int | None:
        if which not in ("Encoder", "Decoder"):
            raise ValueError("which must be Encoder or Decoder")
        value = self.query(handle, f"nvmlDeviceGet{which}Utilization")
        if isinstance(value, (tuple, list)) and value:
            try:
                return int(value[0])
            except (TypeError, ValueError):
                return None
        library = self._native()
        if library is None:
            return None
        try:
            function = getattr(library, f"nvmlDeviceGet{which}Utilization")
            function.restype = ctypes.c_int
            function.argtypes = [
                ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint)
            ]
            utilization, period = ctypes.c_uint(), ctypes.c_uint()
            status = function(
                self._native_handle(handle), ctypes.byref(utilization), ctypes.byref(period)
            )
            return int(utilization.value) if status == 0 else None
        except (OSError, AttributeError, TypeError, ctypes.ArgumentError):
            return None

    def pcie_throughput(self, handle: Any) -> tuple[int | None, int | None]:
        if pynvml is None:
            return None, None
        rx = getattr(pynvml, "NVML_PCIE_UTIL_RX_BYTES", None)
        tx = getattr(pynvml, "NVML_PCIE_UTIL_TX_BYTES", None)
        return (
            self.query(handle, "nvmlDeviceGetPcieThroughput", rx) if rx is not None else None,
            self.query(handle, "nvmlDeviceGetPcieThroughput", tx) if tx is not None else None,
        )

    def throttle_reasons(self, handle: Any) -> list[str] | None:
        """Return decoded current clock-event reasons, not the raw NVML mask.

        This follows NVML's event-reason API and the explicit reason catalogue
        used by the hardware validation script. In particular, it avoids
        enumerating generic mask constants such as ``All`` as active reasons.
        """
        value = self.query(handle, "nvmlDeviceGetCurrentClocksEventReasons")
        if value is None:
            return None
        mask = int(value)
        if mask == 0:
            return ["None"]
        labels = (
            ("nvmlClocksEventReasonGpuIdle", "GPU Idle"),
            ("nvmlClocksEventReasonApplicationsClocksSetting", "Applications Clocks Setting"),
            ("nvmlClocksEventReasonSwPowerCap", "SW Power Cap"),
            ("nvmlClocksEventReasonHwSlowdown", "HW Slowdown"),
            ("nvmlClocksEventReasonSyncBoost", "Sync Boost"),
            ("nvmlClocksEventReasonSwThermalSlowdown", "SW Thermal Slowdown"),
            ("nvmlClocksEventReasonHwThermalSlowdown", "HW Thermal Slowdown"),
            ("nvmlClocksEventReasonHwPowerBrakeSlowdown", "HW Power Brake Slowdown"),
            ("nvmlClocksEventReasonDisplayClockSetting", "Display Clock Setting"),
            ("nvmlClocksThrottleReasonBoardLimit", "TBP Limit"),
            ("nvmlClocksThrottleReasonReliability", "VCore/Freq Limit"),
        )
        active: list[str] = []
        known_mask = 0
        if pynvml is not None:
            for constant, label in labels:
                flag = getattr(pynvml, constant, None)
                if isinstance(flag, int) and flag > 0:
                    known_mask |= flag
                    if mask & flag:
                        active.append(label)
        unknown = mask & ~known_mask
        if unknown:
            active.append(f"Unknown (0x{unknown:x})")
        return active or ["None"]

    def architecture_name(self, handle: Any) -> str | None:
        value = self.query(handle, "nvmlDeviceGetArchitecture")
        if value is None or pynvml is None:
            return None
        for name in dir(pynvml):
            if name.startswith("NVML_DEVICE_ARCH_") and getattr(pynvml, name, object()) == value:
                return name.removeprefix("NVML_DEVICE_ARCH_").replace("_", " ").title()
        return str(value)


_NVML = NVMLAccess()


class NVAPIAccess:
    """Small read-only NVAPI wrapper for thermal sensors and voltage rails."""

    NVAPI_INITIALIZE = 0x0150E828
    NVAPI_ENUM_PHYSICAL_GPUS = 0xE5AC921F
    NVAPI_GPU_GET_THERMAL_SENSORS = 0x65FE3AAD
    NVAPI_GPU_CLIENT_VOLT_RAILS_GET_STATUS = 0x465F9BCF

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._library: Any = None
        self._query: Any = None
        self._initialized = False
        self._handles: list[Any] | None = None
        self._thermal_function: Any = None
        self._voltage_function: Any = None
        self._retry_at = 0.0
        self._initialization_error: str | None = None

    def _initialize(self) -> None:
        if self._initialized:
            return
        if time.monotonic() < self._retry_at:
            raise RuntimeError(self._initialization_error or "NVAPI initialization is temporarily unavailable")
        try:
            self._initialize_once()
        except (OSError, AttributeError, TypeError, RuntimeError, ctypes.ArgumentError) as exc:
            self._initialization_error = str(exc)
            self._retry_at = time.monotonic() + 30.0
            raise

    def _initialize_once(self) -> None:
        self._library = ctypes.CDLL("libnvidia-api.so.1")
        self._query = self._library.nvapi_QueryInterface
        self._query.restype = ctypes.c_void_p
        self._query.argtypes = [ctypes.c_uint32]
        initialize_ptr = self._query(self.NVAPI_INITIALIZE)
        if not initialize_ptr:
            raise RuntimeError("NvAPI_Initialize entry point unavailable")
        initialize = ctypes.CFUNCTYPE(ctypes.c_int)(initialize_ptr)
        status = int(initialize())
        if status != 0:
            raise RuntimeError(f"NvAPI_Initialize failed: 0x{status & 0xffffffff:08x}")

        enum_ptr = self._query(self.NVAPI_ENUM_PHYSICAL_GPUS)
        if not enum_ptr:
            raise RuntimeError("NvAPI_EnumPhysicalGPUs entry point unavailable")
        enum_gpus = ctypes.CFUNCTYPE(
            ctypes.c_int, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint32)
        )(enum_ptr)
        handles = (ctypes.c_void_p * 64)()
        count = ctypes.c_uint32(0)
        status = int(enum_gpus(handles, ctypes.byref(count)))
        if status != 0:
            raise RuntimeError(f"NvAPI_EnumPhysicalGPUs failed: 0x{status & 0xffffffff:08x}")
        self._handles = [handles[index] for index in range(min(count.value, 64))]

        thermal_ptr = self._query(self.NVAPI_GPU_GET_THERMAL_SENSORS)
        voltage_ptr = self._query(self.NVAPI_GPU_CLIENT_VOLT_RAILS_GET_STATUS)
        signature = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
        self._thermal_function = signature(thermal_ptr) if thermal_ptr else None
        self._voltage_function = signature(voltage_ptr) if voltage_ptr else None
        self._initialized = True
        self._retry_at = 0.0
        self._initialization_error = None

    @staticmethod
    def _temperature(raw: int) -> float | None:
        value = raw / 256.0
        if raw <= 0 or not 0.0 < value <= 150.0:
            return None
        return round(value, 1)

    def read(self, gpu_index: int = 0) -> dict[str, Any]:
        """Read core/hotspot and all six VRAM-chip temperatures plus core voltage."""
        with self._lock:
            status: dict[str, Any] = {
                "nvapi_available": False,
                "thermal_available": False,
                "voltage_available": False,
                "core_temperature_available": False,
                "core_temperature_c": None,
                "hotspot_temperature_available": False,
                "hotspot_temperature_c": None,
                "memory_temperature_available": False,
                "memory_temperature_c": None,
            }
            for index in range(6):
                status[f"memory_chip_{index}_available"] = False
                status[f"memory_chip_{index}_temperature_c"] = None
            result: dict[str, Any] = {
                "core_temp_c": None,
                "hotspot_temp_c": None,
                "memory_temp_c": None,
                "memory_chip_temps_c": [None] * 6,
                "core_voltage_v": None,
                "status": status,
            }
            try:
                self._initialize()
                status["nvapi_available"] = True
                assert self._handles is not None
                if gpu_index < 0 or gpu_index >= len(self._handles):
                    raise RuntimeError(f"NVAPI GPU index {gpu_index} is unavailable")
                handle = self._handles[gpu_index]

                if self._thermal_function is not None:
                    # Thermal-settings v2 exposes eight Q8.8 readings at offset 40:
                    # core, hotspot, then six individual VRAM chips.
                    thermal_buffer = ctypes.create_string_buffer(168)
                    struct.pack_into("<II", thermal_buffer, 0, 168 | (2 << 16), 0xFF)
                    thermal_status = int(self._thermal_function(handle, thermal_buffer))
                    if thermal_status == 0:
                        raw_temperatures = struct.unpack_from("<8i", thermal_buffer, 40)
                        decoded = [self._temperature(raw) for raw in raw_temperatures]
                        result["core_temp_c"], result["hotspot_temp_c"] = decoded[:2]
                        result["memory_chip_temps_c"] = decoded[2:8]
                        available_memory = [value for value in decoded[2:8] if value is not None]
                        result["memory_temp_c"] = max(available_memory) if available_memory else None
                        status["thermal_available"] = any(value is not None for value in decoded[:2] + decoded[2:8])
                        status["core_temperature_available"] = decoded[0] is not None
                        status["core_temperature_c"] = decoded[0]
                        status["hotspot_temperature_available"] = decoded[1] is not None
                        status["hotspot_temperature_c"] = decoded[1]
                        status["memory_temperature_available"] = result["memory_temp_c"] is not None
                        status["memory_temperature_c"] = result["memory_temp_c"]
                        for index, value in enumerate(result["memory_chip_temps_c"]):
                            status[f"memory_chip_{index}_available"] = value is not None
                            status[f"memory_chip_{index}_temperature_c"] = value
                    else:
                        # Compatibility with drivers that expose only thermal v1.
                        # It reports one memory sensor rather than six chip sensors.
                        thermal_buffer = ctypes.create_string_buffer(60)
                        struct.pack_into("<II", thermal_buffer, 0, 60 | (1 << 16), 0x7)
                        legacy_status = int(self._thermal_function(handle, thermal_buffer))
                        if legacy_status == 0:
                            core_raw, hotspot_raw, memory_raw = struct.unpack_from("<iii", thermal_buffer, 40)
                            core, hotspot, memory = (
                                self._temperature(core_raw), self._temperature(hotspot_raw),
                                self._temperature(memory_raw),
                            )
                            result["core_temp_c"] = core
                            result["hotspot_temp_c"] = hotspot
                            result["memory_chip_temps_c"][0] = memory
                            result["memory_temp_c"] = memory
                            status["thermal_available"] = any(value is not None for value in (core, hotspot, memory))
                            status["core_temperature_available"] = core is not None
                            status["core_temperature_c"] = core
                            status["hotspot_temperature_available"] = hotspot is not None
                            status["hotspot_temperature_c"] = hotspot
                            status["memory_temperature_available"] = memory is not None
                            status["memory_temperature_c"] = memory
                            status["memory_chip_0_available"] = memory is not None
                            status["memory_chip_0_temperature_c"] = memory
                            status["thermal_api_version"] = 1
                        else:
                            status["thermal_error"] = f"NVAPI thermal query failed: 0x{legacy_status & 0xffffffff:08x}"
                else:
                    status["thermal_error"] = "NVAPI thermal entry point unavailable"

                if self._voltage_function is not None:
                    voltage_buffer = ctypes.create_string_buffer(76)
                    struct.pack_into("<I", voltage_buffer, 0, 76 | (1 << 16))
                    voltage_status = int(self._voltage_function(handle, voltage_buffer))
                    if voltage_status == 0:
                        microvolts = struct.unpack_from("<I", voltage_buffer, 40)[0]
                        voltage = microvolts / 1_000_000.0
                        if 0.1 <= voltage <= 2.5:
                            result["core_voltage_v"] = round(voltage, 3)
                            status["voltage_available"] = True
                    else:
                        status["voltage_error"] = f"NVAPI voltage query failed: 0x{voltage_status & 0xffffffff:08x}"
                else:
                    status["voltage_error"] = "NVAPI voltage entry point unavailable"
            except (OSError, AttributeError, TypeError, ValueError, RuntimeError, ctypes.ArgumentError) as exc:
                status["error"] = str(exc)
            return result



_NVAPI = NVAPIAccess()


class GPUCollector(HwmonReader):
    def __init__(self, sys_root: Path, gpu_index: int = 0, nvapi_index: int = 0, pci_bus_id: str | None = None):
        super().__init__(sys_root)
        self.gpu_index = int(gpu_index)
        self.nvapi_index = int(nvapi_index)
        self.pci_bus_id = _normalize_bus_id(pci_bus_id) if pci_bus_id else None
        self.discovery_cache = PathDiscoveryCache()

    def device(self) -> tuple[Any, dict[str, Any]] | None:
        return _NVML.device(self.gpu_index, self.pci_bus_id)

    def _pci_device(self, bus_id: str | None) -> Path | None:
        if not bus_id:
            return None
        path = self.sys_root / "bus/pci/devices" / bus_id
        return path if path.exists() else None

    def _hwmon_paths(self, bus_id: str | None) -> list[Path]:
        device = self._pci_device(bus_id)
        if device is None:
            return []
        key = ("gpu_hwmon", bus_id)
        return self.discovery_cache.get(
            key,
            lambda: sorted(path for path in (device / "hwmon").glob("hwmon*") if path.is_dir()),
        )

    def hwmon_readings(self, bus_id: str | None) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for hwmon in self._hwmon_paths(bus_id):
            chip = self.read_text(hwmon / "name") or hwmon.name
            for input_path in sorted(hwmon.glob("temp*_input")):
                stem = input_path.name.removesuffix("_input")
                raw = self.read_text(input_path)
                try:
                    value = int(raw) / 1000.0 if raw is not None else None
                except ValueError:
                    value = None
                if value is not None:
                    label = self.read_text(hwmon / f"{stem}_label") or stem
                    result[f"{chip}.{label}"] = {"value": value, "unit": "°C"}
            for input_path in sorted(hwmon.glob("fan*_input")):
                raw = self.read_text(input_path)
                try:
                    value = int(raw) if raw is not None else None
                except ValueError:
                    value = None
                if value is not None:
                    result[f"{chip}.{input_path.stem}"] = {"value": value, "unit": "RPM"}
            for input_path in sorted(hwmon.glob("power*_average")):
                raw = self.read_text(input_path)
                try:
                    value = int(raw) / 1_000_000.0 if raw is not None else None
                except ValueError:
                    value = None
                if value is not None:
                    result[f"{chip}.{input_path.stem}"] = {"value": value, "unit": "W"}
        return result

    def _upstream_bridge(self, device: Path) -> dict[str, Any] | None:
        try:
            resolved = device.resolve(strict=True)
        except OSError:
            return None
        for parent in resolved.parents:
            if not PCI_BDF_RE.fullmatch(parent.name):
                continue
            values = self._pci_attributes(parent)
            if values.get("vendor_id") is not None:
                values["bus_id"] = parent.name
                return values
        return None

    def _pci_attributes(self, device: Path) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for key in (
            "vendor", "device", "subsystem_vendor", "subsystem_device", "class",
            "revision", "numa_node", "max_link_speed", "max_link_width",
        ):
            value = read_text(device / key)
            if value is not None:
                output_key = {
                    "vendor": "vendor_id", "device": "device_id",
                    "subsystem_vendor": "subsystem_vendor_id",
                    "subsystem_device": "subsystem_device_id",
                }.get(key, key)
                if key == "numa_node":
                    try:
                        values[output_key] = int(value)
                    except ValueError:
                        values[output_key] = None
                else:
                    values[output_key] = value
        try:
            values["kernel_driver"] = (device / "driver").resolve(strict=True).name
        except OSError:
            values["kernel_driver"] = None
        return values

    def pcie_info(self, bus_id: str | None, handle: Any) -> dict[str, Any]:
        result: dict[str, Any] = {"bus_id": bus_id}
        device = self._pci_device(bus_id)
        if device is not None:
            result.update(self._pci_attributes(device))
            result["upstream_bridge"] = self._upstream_bridge(device)
        result["pci_generation_max"] = _NVML.query(handle, "nvmlDeviceGetMaxPcieLinkGeneration") if handle is not None else None
        result["pci_generation_gpu_max"] = _NVML.query(handle, "nvmlDeviceGetGpuMaxPcieLinkGeneration") if handle is not None else None
        result["pci_width_max"] = _NVML.query(handle, "nvmlDeviceGetMaxPcieLinkWidth") if handle is not None else None
        return result

    def pcie_metrics(self, bus_id: str | None, handle: Any) -> dict[str, Metric]:
        """Publish PCIe inventory as scalar metrics, matching other device caches."""
        info = self.pcie_info(bus_id, handle)
        result: dict[str, Metric] = {}
        text_fields = (
            "bus_id", "vendor_id", "device_id", "subsystem_vendor_id",
            "subsystem_device_id", "class", "revision", "max_link_speed",
            "max_link_width", "kernel_driver",
        )
        for field in text_fields:
            _metric_value(result, f"gpu.pcie.{field}", info.get(field), "text", "pci_sysfs")
        _metric_value(result, "gpu.pcie.numa_node", info.get("numa_node"), "index", "pci_sysfs")
        bridge = info.get("upstream_bridge") or {}
        for field in text_fields:
            _metric_value(
                result, f"gpu.pcie.upstream_bridge.{field}", bridge.get(field), "text", "pci_sysfs"
            )
        _metric_value(result, "gpu.pcie.upstream_bridge.numa_node", bridge.get("numa_node"), "index", "pci_sysfs")
        _metric_value(result, "gpu.pcie.generation_max", info.get("pci_generation_max"), "generation", "nvml")
        _metric_value(result, "gpu.pcie.generation_gpu_max", info.get("pci_generation_gpu_max"), "generation", "nvml")
        _metric_value(result, "gpu.pcie.width_max", info.get("pci_width_max"), "lanes", "nvml")
        return result

    def identity_metrics(self) -> dict[str, Metric]:
        selected = self.device()
        handle, info = selected if selected is not None else (None, {})
        memory = _NVML.memory_info(handle) if handle is not None else None
        vbios = _NVML.query(handle, "nvmlDeviceGetVbiosVersion") if handle is not None else None
        driver = _NVML.call("nvmlSystemGetDriverVersion")
        limits = _NVML.power_limit_constraints(handle) if handle is not None else None
        default_limit = _NVML.query(handle, "nvmlDeviceGetPowerManagementDefaultLimit") if handle is not None else None
        minimum_w = limits[0] / 1000.0 if limits is not None else None
        maximum_w = limits[1] / 1000.0 if limits is not None else None
        default_w = default_limit / 1000.0 if isinstance(default_limit, (int, float)) else None
        result: dict[str, Metric] = {}
        _metric_value(result, "gpu.name", info.get("name"), "text", "nvml")
        _metric_value(result, "gpu.uuid", info.get("uuid"), "text", "nvml")
        _metric_value(result, "gpu.pci_bus_id", info.get("pci_bus_id"), "text", "nvml")
        _metric_value(result, "gpu.driver_version", _decode_text(driver), "text", "nvml")
        _metric_value(result, "gpu.architecture", _NVML.architecture_name(handle) if handle is not None else None, "text", "nvml")
        _metric_value(result, "gpu.vbios_version", _decode_text(vbios), "text", "nvml")
        _metric_value(result, "gpu.vram_total_mib", _mib(memory.get("total")) if memory else None, "MiB", "nvml")
        _metric_value(result, "gpu.power_limit_min_w", minimum_w, "W", "nvml")
        _metric_value(result, "gpu.power_limit_max_w", maximum_w, "W", "nvml")
        _metric_value(result, "gpu.power_limit_default_w", default_w, "W", "nvml")
        result.update(self.pcie_metrics(info.get("pci_bus_id"), handle))
        return result

    def telemetry_metrics(self) -> dict[str, Metric]:
        selected = self.device()
        handle = selected[0] if selected is not None else None
        result: dict[str, Metric] = {}
        if handle is None:
            values: dict[str, tuple[Any, str]] = {
                "gpu.temperature_c": (None, "°C"), "gpu.utilization_pct": (None, "%"),
                "gpu.memory_utilization_pct": (None, "%"), "gpu.core_clock_mhz": (None, "MHz"),
                "gpu.sm_clock_mhz": (None, "MHz"), "gpu.memory_clock_mhz": (None, "MHz"),
                "gpu.video_clock_mhz": (None, "MHz"), "gpu.power_w": (None, "W"),
                "gpu.energy_j": (None, "J"), "gpu.performance_state": (None, "index"),
                "gpu.encoder_utilization_pct": (None, "%"), "gpu.decoder_utilization_pct": (None, "%"),
                "gpu.pcie_generation_current": (None, "generation"), "gpu.pcie_width_current": (None, "lanes"),
                "gpu.throttle_reasons": (None, "json"),
            }
            for name, (value, unit) in values.items():
                _metric_value(result, name, value, unit, "nvml")
            return result

        temperature = _NVML.query(handle, "nvmlDeviceGetTemperature", getattr(pynvml, "NVML_TEMPERATURE_GPU", 0))
        utilization = _NVML.query(handle, "nvmlDeviceGetUtilizationRates")
        clocks: dict[str, Any] = {}
        for label, constant in (
            ("graphics", "NVML_CLOCK_GRAPHICS"), ("sm", "NVML_CLOCK_SM"),
            ("memory", "NVML_CLOCK_MEM"), ("video", "NVML_CLOCK_VIDEO"),
        ):
            clock_type = getattr(pynvml, constant, None) if pynvml is not None else None
            clocks[label] = _NVML.query(handle, "nvmlDeviceGetClockInfo", clock_type) if clock_type is not None else None
        power_mw = _NVML.query(handle, "nvmlDeviceGetPowerUsage")
        energy_mj = _NVML.query(handle, "nvmlDeviceGetTotalEnergyConsumption")
        performance_state = _NVML.query(handle, "nvmlDeviceGetPerformanceState")
        encoder = _NVML.encoder_decoder_utilization(handle, "Encoder")
        decoder = _NVML.encoder_decoder_utilization(handle, "Decoder")
        pcie_generation = _NVML.query(handle, "nvmlDeviceGetCurrPcieLinkGeneration")
        pcie_width = _NVML.query(handle, "nvmlDeviceGetCurrPcieLinkWidth")
        throttle = _NVML.throttle_reasons(handle)
        gpu_util = getattr(utilization, "gpu", None) if utilization is not None else None
        memory_util = getattr(utilization, "memory", None) if utilization is not None else None
        values = {
            "gpu.temperature_c": (temperature, "°C"),
            "gpu.utilization_pct": (gpu_util, "%"),
            "gpu.memory_utilization_pct": (memory_util, "%"),
            "gpu.core_clock_mhz": (clocks["graphics"], "MHz"),
            "gpu.sm_clock_mhz": (clocks["sm"], "MHz"),
            "gpu.memory_clock_mhz": (clocks["memory"], "MHz"),
            "gpu.video_clock_mhz": (clocks["video"], "MHz"),
            "gpu.power_w": (power_mw / 1000.0 if isinstance(power_mw, (int, float)) else None, "W"),
            "gpu.energy_j": (energy_mj / 1000.0 if isinstance(energy_mj, (int, float)) else None, "J"),
            "gpu.performance_state": (performance_state, "index"),
            "gpu.encoder_utilization_pct": (encoder, "%"),
            "gpu.decoder_utilization_pct": (decoder, "%"),
            "gpu.pcie_generation_current": (pcie_generation, "generation"),
            "gpu.pcie_width_current": (pcie_width, "lanes"),
            "gpu.throttle_reasons": (throttle, "json"),
        }
        for name, (value, unit) in values.items():
            _metric_value(result, name, value, unit, "nvml")
        return result

    def memory_fan_metrics(self) -> dict[str, Metric]:
        selected = self.device()
        handle = selected[0] if selected is not None else None
        memory = _NVML.memory_info(handle) if handle is not None else None
        power_limit_mw = _NVML.query(handle, "nvmlDeviceGetEnforcedPowerLimit") if handle is not None else None
        fan_percent = _NVML.query(handle, "nvmlDeviceGetFanSpeed") if handle is not None else None
        fan_rpm = _NVML.fan_speed_rpm(handle, 0) if handle is not None else None
        result: dict[str, Metric] = {}
        _metric_value(result, "gpu.vram_used_mib", _mib(memory.get("used")) if memory else None, "MiB", "nvml")
        _metric_value(result, "gpu.vram_reserved_mib", _mib(memory.get("reserved")) if memory and memory.get("reserved") is not None else None, "MiB", "nvml")
        _metric_value(result, "gpu.vram_free_mib", _mib(memory.get("free")) if memory else None, "MiB", "nvml")
        _metric_value(result, "gpu.power_limit_w", power_limit_mw / 1000.0 if isinstance(power_limit_mw, (int, float)) else None, "W", "nvml")
        _metric_value(result, "gpu.fan_speed_pct", fan_percent, "%", "nvml")
        _metric_value(result, "gpu.fan_speed_rpm", fan_rpm, "RPM", "nvml")
        return result

    def sensor_metrics(self) -> dict[str, Metric]:
        selected = self.device()
        info = selected[1] if selected is not None else {}
        readings = _NVAPI.read(self.nvapi_index)
        bus_id = info.get("pci_bus_id") or self.pci_bus_id
        hwmon = self.hwmon_readings(bus_id)
        result: dict[str, Metric] = {}
        _metric_value(result, "gpu.hotspot_temperature_c", readings.get("hotspot_temp_c"), "°C", "nvapi")
        _metric_value(result, "gpu.memory_temperature_c", readings.get("memory_temp_c"), "°C", "nvapi")
        _metric_value(result, "gpu.voltage_v", readings.get("core_voltage_v"), "V", "nvapi")
        chip_temperatures = readings.get("memory_chip_temps_c", [None] * 6)
        for index in range(6):
            value = chip_temperatures[index] if index < len(chip_temperatures) else None
            _metric_value(result, f"gpu.memory_chip_{index}_temperature_c", value, "°C", "nvapi")
        status = dict(readings.get("status", {}))
        status_values: dict[str, tuple[Any, str]] = {
            "nvapi_available": (status.get("nvapi_available", False), "bool"),
            "thermal_available": (status.get("thermal_available", False), "bool"),
            "voltage_available": (status.get("voltage_available", False), "bool"),
            "core_temperature_available": (status.get("core_temperature_available", False), "bool"),
            "core_temperature_c": (status.get("core_temperature_c"), "°C"),
            "hotspot_temperature_available": (status.get("hotspot_temperature_available", False), "bool"),
            "memory_temperature_available": (status.get("memory_temperature_available", False), "bool"),
            "hwmon_available": (bool(hwmon), "bool"),
            "hwmon_sensor_count": (len(hwmon), "count"),
        }
        for index in range(6):
            status_values[f"memory_chip_{index}_available"] = (
                status.get(f"memory_chip_{index}_available", False), "bool"
            )
        for field, (value, unit) in status_values.items():
            _metric_value(result, f"gpu.sensor_status.{field}", value, unit, "nvapi+hwmon")
        # Errors are separate text metrics, rather than nested inside a JSON status blob.
        for field in ("error", "thermal_error", "voltage_error"):
            _metric_value(result, f"gpu.sensor_status.{field}", status.get(field), "text", "nvapi")
        _metric_value(result, "gpu.sensors", hwmon, "json", "hwmon")
        return result

    def pcie_throughput_metrics(self) -> dict[str, Metric]:
        selected = self.device()
        handle = selected[0] if selected is not None else None
        rx, tx = _NVML.pcie_throughput(handle) if handle is not None else (None, None)
        result: dict[str, Metric] = {}
        _metric_value(result, "gpu.pcie_rx_kb_s", rx, "kB/s", "nvml")
        _metric_value(result, "gpu.pcie_tx_kb_s", tx, "kB/s", "nvml")
        return result

    def collect_metric(self, metric: dict[str, Any]) -> dict[str, Metric]:
        name = metric.get("name")
        if name == "gpu_identity":
            return self.identity_metrics()
        if name == "gpu_telemetry":
            return self.telemetry_metrics()
        if name == "gpu_memory_fan":
            return self.memory_fan_metrics()
        if name == "gpu_sensors":
            return self.sensor_metrics()
        if name == "gpu_pcie_throughput":
            return self.pcie_throughput_metrics()
        raise ValueError(f"unsupported GPU metric group: {name!r}")


_STATE: dict[tuple[str, int, int, str | None], GPUCollector] = {}
_STATE_LOCK = threading.Lock()


@register("gpu.collect_metric")
def collect_gpu_metric(settings: dict[str, Any]) -> dict[str, Metric]:
    metric = settings.get("metric")
    if not isinstance(metric, dict):
        raise ValueError("settings.metric must be an object")
    sys_root = Path(settings.get("sys_root", "/sys"))
    raw_gpu_index = settings.get("gpu_index", 0)
    raw_nvapi_index = settings.get("nvapi_index", raw_gpu_index)
    if isinstance(raw_gpu_index, bool) or not isinstance(raw_gpu_index, int) or raw_gpu_index < 0:
        raise ValueError("settings.gpu_index must be a non-negative integer")
    if isinstance(raw_nvapi_index, bool) or not isinstance(raw_nvapi_index, int) or raw_nvapi_index < 0:
        raise ValueError("settings.nvapi_index must be a non-negative integer")
    gpu_index = raw_gpu_index
    nvapi_index = raw_nvapi_index
    pci_bus_id = settings.get("pci_bus_id")
    if pci_bus_id is not None:
        if not isinstance(pci_bus_id, str) or not PCI_BDF_RE.fullmatch(pci_bus_id.strip()):
            raise ValueError("settings.pci_bus_id must be a PCI BDF address")
        pci_bus_id = _normalize_bus_id(pci_bus_id)
    key = (str(sys_root), gpu_index, nvapi_index, pci_bus_id)
    with _STATE_LOCK:
        collector = _STATE.get(key)
        if collector is None:
            collector = _STATE[key] = GPUCollector(sys_root, gpu_index, nvapi_index, pci_bus_id)
    return collector.collect_metric(metric)


def _shutdown() -> None:
    with _STATE_LOCK:
        for collector in _STATE.values():
            collector.close()
        _STATE.clear()
    _NVML.shutdown()


atexit.register(_shutdown)
