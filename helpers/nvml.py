"""Shared, direct NVML access for NVIDIA GPU telemetry.

The module talks to NVIDIA's Management Library through pynvml (distribution:
 nvidia-ml-py). No daemon, CLI, or third-party GPU monitoring service is used.
"""
from __future__ import annotations

import atexit
import ctypes
import threading
import re
from typing import Any

try:
    import pynvml  # type: ignore
except ImportError:  # Keep non-NVIDIA systems and the rest of telemetry operational.
    pynvml = None

_lock = threading.RLock()
_initialized = False


def available() -> bool:
    return pynvml is not None


def initialize() -> None:
    global _initialized
    with _lock:
        if _initialized:
            return
        if pynvml is None:
            raise RuntimeError("Python NVML bindings are unavailable (install nvidia-ml-py)")
        try:
            pynvml.nvmlInit()
            _initialized = True
        except Exception as exc:
            raise RuntimeError(f"NVML initialization failed: {exc}") from exc


def shutdown() -> None:
    global _initialized
    with _lock:
        if _initialized and pynvml is not None:
            try:
                pynvml.nvmlShutdown()
            except Exception:
                pass
        _initialized = False


atexit.register(shutdown)


def error_name(exc: BaseException) -> str:
    if pynvml is not None:
        try:
            return str(pynvml.nvmlErrorString(exc.value))  # type: ignore[attr-defined]
        except Exception:
            pass
    return str(exc)


def _normalize_bus_id(value: str) -> str:
    value = value.split("\x00", 1)[0].strip().lower()
    match = re.fullmatch(r"([0-9a-f]{4,8}):([0-9a-f]{2}):([0-9a-f]{2})\.([0-7])", value)
    if not match:
        return value
    domain = f"{int(match.group(1), 16):04x}"
    return f"{domain}:{match.group(2)}:{match.group(3)}.{match.group(4)}"


def devices() -> list[dict[str, Any]]:
    """Return discovered NVIDIA devices with stable UUID and PCI identity."""
    initialize()
    assert pynvml is not None
    nvml = pynvml

    result: list[dict[str, Any]] = []

    with _lock:
        count = nvml.nvmlDeviceGetCount()

        for index in range(count):
            handle = nvml.nvmlDeviceGetHandleByIndex(index)
            uuid = _safe(lambda: nvml.nvmlDeviceGetUUID(handle)) or f"index:{index}"
            name = _safe(lambda: nvml.nvmlDeviceGetName(handle))
            pci = _safe(lambda: nvml.nvmlDeviceGetPciInfo(handle))

            bus_id = None
            if pci is not None:
                raw = getattr(pci, "busId", None)
                if isinstance(raw, bytes):
                    raw = raw.decode(errors="replace")
                bus_id = _normalize_bus_id(str(raw)) if raw else None

            result.append({
                "index": index,
                "uuid": str(uuid),
                "name": _decode(name),
                "pci_bus_id": bus_id,
                "handle": handle,
            })

    return result


def _decode(value):
    return value.decode(errors="replace") if isinstance(value, bytes) else value


def _safe(fn):
    try:
        return fn()
    except Exception:
        return None


def primary_device(records: list[dict[str, Any]]) -> dict[str, Any] | None:
    return records[0] if records else None


def query(handle, function_name: str, *args):
    """Call an optional NVML function; return None when unsupported/unavailable."""
    initialize()
    assert pynvml is not None
    fn = getattr(pynvml, function_name, None)
    if fn is None:
        return None
    try:
        return fn(handle, *args)
    except Exception:
        return None



_native_library = None


def _native_lib():
    """Return the loaded NVML shared library for APIs missing/broken in bindings."""
    global _native_library
    if _native_library is None:
        _native_library = ctypes.CDLL("libnvidia-ml.so.1")
    return _native_library


def _native_device_handle(handle):
    try:
        return ctypes.cast(handle, ctypes.c_void_p)
    except (TypeError, ctypes.ArgumentError):
        value = getattr(handle, "value", handle)
        return ctypes.c_void_p(value)


def power_limit_constraints(handle):
    """Return (minimum, maximum) power limits in milliwatts."""
    value = query(handle, "nvmlDeviceGetPowerManagementLimitConstraints")
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return tuple(int(item) for item in value)

    # Use the documented C signature as a fallback. This also avoids losing
    # useful functionality when a Python binding wrapper is incompatible.
    try:
        function = _native_lib().nvmlDeviceGetPowerManagementLimitConstraints
        function.restype = ctypes.c_int
        function.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint)
        ]
        minimum, maximum = ctypes.c_uint(), ctypes.c_uint()
        status = function(_native_device_handle(handle), ctypes.byref(minimum), ctypes.byref(maximum))
        if status == 0:
            return minimum.value, maximum.value
    except (OSError, AttributeError, TypeError, ctypes.ArgumentError):
        pass
    return None


class _NvmlFanSpeedInfoV1(ctypes.Structure):
    """ABI layout of nvmlFanSpeedInfo_v1_t from nvml.h."""
    _fields_ = [
        ("version", ctypes.c_uint),
        ("fan", ctypes.c_uint),
        ("speed", ctypes.c_uint),
    ]


_NVML_FAN_SPEED_INFO_V1_VERSION = ctypes.sizeof(_NvmlFanSpeedInfoV1) | (1 << 24)


def fan_speed_rpm(handle, fan: int = 0):
    """Return the intended RPM for one fan using the NVML RPM API.

    NVML added nvmlDeviceGetFanSpeedRPM in driver 565. The API takes a
    versioned nvmlFanSpeedInfo_t structure; fan indices are zero-based.
    """
    try:
        function = _native_lib().nvmlDeviceGetFanSpeedRPM
        function.restype = ctypes.c_int
        function.argtypes = [ctypes.c_void_p, ctypes.POINTER(_NvmlFanSpeedInfoV1)]
        info = _NvmlFanSpeedInfoV1()
        info.version = _NVML_FAN_SPEED_INFO_V1_VERSION
        info.fan = int(fan)
        status = function(_native_device_handle(handle), ctypes.byref(info))
        return int(info.speed) if status == 0 else None
    except (OSError, AttributeError, TypeError, ValueError, ctypes.ArgumentError):
        return None


def _encoder_decoder_native(handle, which: str):
    try:
        function = getattr(_native_lib(), f"nvmlDeviceGet{which}Utilization")
        function.restype = ctypes.c_int
        function.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint)
        ]
        utilization, period = ctypes.c_uint(), ctypes.c_uint()
        status = function(
            _native_device_handle(handle), ctypes.byref(utilization), ctypes.byref(period)
        )
        return utilization.value if status == 0 else None
    except (OSError, AttributeError, TypeError, ctypes.ArgumentError):
        return None

def call(function_name: str, *args):
    """Call a system-level NVML function (for example NVML version)."""
    initialize()
    assert pynvml is not None
    fn = getattr(pynvml, function_name, None)
    if fn is None:
        return None
    try:
        return fn(*args)
    except Exception:
        return None


def architecture_name(handle) -> str | None:
    if pynvml is None:
        return None
    value = query(handle, "nvmlDeviceGetArchitecture")
    if value is None:
        return None
    for name in dir(pynvml):
        if name.startswith("NVML_DEVICE_ARCH_") and getattr(pynvml, name, object()) == value:
            return name.removeprefix("NVML_DEVICE_ARCH_").replace("_", " ").title()
    return str(value)


def temperature(handle, sensor_name="NVML_TEMPERATURE_GPU"):
    if pynvml is None:
        return None
    sensor = getattr(pynvml, sensor_name, None)
    if sensor is None:
        return None
    return query(handle, "nvmlDeviceGetTemperature", sensor)


def power_limit_w(handle, function_name: str, *args):
    value = query(handle, function_name, *args)
    return value / 1000.0 if isinstance(value, (int, float)) else None


def utilization(handle):
    value = query(handle, "nvmlDeviceGetUtilizationRates")
    if value is None:
        return None, None
    return getattr(value, "gpu", None), getattr(value, "memory", None)


class _NvmlMemoryV2(ctypes.Structure):
    """ABI layout of nvmlMemory_v2_t from nvml.h."""
    _fields_ = [
        ("version", ctypes.c_uint),
        ("total", ctypes.c_uint64),
        ("reserved", ctypes.c_uint64),
        ("free", ctypes.c_uint64),
        ("used", ctypes.c_uint64),
    ]


# NVML_STRUCT_VERSION(Memory, 2): sizeof(nvmlMemory_v2_t) | (2 << 24).
_NVML_MEMORY_V2_VERSION = ctypes.sizeof(_NvmlMemoryV2) | (2 << 24)


def _memory_info_v2(handle):
    """Read the versioned memory structure even when pynvml lacks its wrapper."""
    try:
        library = ctypes.CDLL("libnvidia-ml.so.1")
        function = library.nvmlDeviceGetMemoryInfo_v2
    except (OSError, AttributeError):
        return None

    function.restype = ctypes.c_int
    function.argtypes = [ctypes.c_void_p, ctypes.POINTER(_NvmlMemoryV2)]
    try:
        native_handle = ctypes.cast(handle, ctypes.c_void_p)
    except (TypeError, ctypes.ArgumentError):
        native_handle = ctypes.c_void_p(getattr(handle, "value", None))
    value = _NvmlMemoryV2()
    value.version = _NVML_MEMORY_V2_VERSION
    try:
        status = function(native_handle, ctypes.byref(value))
    except (OSError, TypeError, ctypes.ArgumentError):
        return None
    if status != 0:
        return None

    # NVML v2 reports reserved memory as a separate field. Keep the raw
    # values separate; `used` is the value returned by NVML and must not be
    # recombined with `reserved` by the collector.
    if value.total == 0 or value.free > value.total or value.used > value.total:
        return None
    return {
        "total": int(value.total),
        "used": int(value.used),
        "free": int(value.free),
        "reserved": int(value.reserved),
        "used_including_reserved": int(value.used + value.reserved),
        "source": "nvml_v2",
    }


def memory_info(handle):
    value = _memory_info_v2(handle)
    if value is not None:
        return value
    value = query(handle, "nvmlDeviceGetMemoryInfo")
    if value is None:
        return None
    return {
        "total": int(value.total), "used": int(value.used),
        "free": int(value.free), "reserved": None,
        "used_including_reserved": int(value.used + value.reserved), "source": "nvml_v1",
    }


def clocks(handle):
    if pynvml is None:
        return {}
    result = {}
    for label, constant in (("graphics", "NVML_CLOCK_GRAPHICS"),
                            ("sm", "NVML_CLOCK_SM"),
                            ("memory", "NVML_CLOCK_MEM"),
                            ("video", "NVML_CLOCK_VIDEO")):
        kind = getattr(pynvml, constant, None)
        result[label] = query(handle, "nvmlDeviceGetClockInfo", kind) if kind is not None else None
    return result


def pcie_throughput(handle):
    if pynvml is None:
        return None, None
    rx = getattr(pynvml, "NVML_PCIE_UTIL_RX_BYTES", None)
    tx = getattr(pynvml, "NVML_PCIE_UTIL_TX_BYTES", None)
    return (query(handle, "nvmlDeviceGetPcieThroughput", rx) if rx is not None else None,
            query(handle, "nvmlDeviceGetPcieThroughput", tx) if tx is not None else None)


def encoder_decoder_utilization(handle, which: str):
    if which not in {"Encoder", "Decoder"}:
        raise ValueError("which must be 'Encoder' or 'Decoder'")
    value = query(handle, f"nvmlDeviceGet{which}Utilization")
    if isinstance(value, (tuple, list)) and value:
        return int(value[0])
    native_value = _encoder_decoder_native(handle, which)
    return native_value


def throttle_reasons(handle):
    value = query(handle, "nvmlDeviceGetCurrentClocksThrottleReasons")
    if value is None:
        return None
    if pynvml is None:
        return int(value)
    names = []
    for name in dir(pynvml):
        if name.startswith("nvmlClocksThrottleReason") and name != "nvmlClocksThrottleReasonNone":
            flag = getattr(pynvml, name, 0)
            if isinstance(flag, int) and flag and value & flag:
                names.append(name.removeprefix("nvmlClocksThrottleReason"))
    return {"mask": int(value), "active": names}
