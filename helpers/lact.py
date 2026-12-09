"""Optional, read-only temperature fallback through the LACT daemon API.

Only the lightweight ``list_devices`` and ``device_stats`` commands are used.
The collector deliberately never calls ``device_info`` or any configuration
command, avoiding LACT's static device/API discovery paths.
"""
from __future__ import annotations

import json
import math
import socket
from typing import Any

DEFAULT_SOCKET = "/run/lactd.sock"


class LactError(RuntimeError):
    """LACT socket/API request failed."""


def _request(sock: socket.socket, command: str, args: dict | None = None) -> Any:
    request: dict[str, Any] = {"command": command}
    if args is not None:
        request["args"] = args
    sock.sendall(json.dumps(request, separators=(",", ":")).encode() + b"\n")

    stream = sock.makefile("rb")
    try:
        line = stream.readline()
    finally:
        stream.close()

    if not line:
        raise LactError(f"LACT closed the socket during {command}")
    try:
        response = json.loads(line)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LactError(f"invalid JSON response to {command}: {exc}") from exc
    
    if not isinstance(response, dict) or response.get("status") != "ok":
        detail = response.get("data") if isinstance(response, dict) else response
        raise LactError(f"LACT {command} failed: {detail}")
    
    return response.get("data")


def _normalise_pci(bus_id: str | None) -> str | None:
    if not isinstance(bus_id, str):
        return None
    value = bus_id.strip().lower()
    if not value:
        return None
    # NVML commonly returns 8 hex domain digits; Linux sysfs and LACT use 4.
    if ":" in value:
        domain, rest = value.split(":", 1)
        value = f"{domain[-4:]}:{rest}"
    return value


def _device_id(devices: Any, bus_id: str | None) -> str | None:
    wanted = _normalise_pci(bus_id)
    if wanted is None or not isinstance(devices, list):
        return None
    matches = []
    for item in devices:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        candidate = _normalise_pci(item["id"].rsplit("-", 1)[-1])
        if candidate == wanted:
            matches.append(item["id"])
    return matches[0] if len(matches) == 1 else None


def _temperature_value(entry: Any) -> float | None:
    """Extract a Celsius scalar from LACT's serialized TemperatureEntry."""
    value = entry
    if isinstance(value, dict):
        # LACT's Temperature is an internally tagged value; tolerate both its
        # current representation and simple numeric test fixtures.
        for key in ("value", "temperature", "current", "celsius"):
            if key in value:
                value = value[key]
                break
        else:
            return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) and -40.0 <= result <= 150.0 else None


def _voltage_value(value: Any) -> float | None:
    """Convert LACT's NVIDIA GPU voltage from millivolts to volts."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    millivolts = float(value)
    if not math.isfinite(millivolts) or not 100.0 <= millivolts <= 2000.0:
        return None
    return millivolts / 1000.0


def read_gpu_sensors(bus_id: str | None, configured_temperatures: dict[str, str],
                     voltage_sensor: str | None = None,
                     socket_path: str = DEFAULT_SOCKET, timeout_ms: int = 250
                     ) -> tuple[dict[str, float | None], float | None, dict[str, dict]]:
    """Read configured temperatures and optional GPU voltage from one stats call."""
    values: dict[str, float | None] = {alias: None for alias in configured_temperatures}
    status: dict[str, dict] = {
        alias: {"sensor": sensor, "available": False, "error": None}
        for alias, sensor in configured_temperatures.items()
    }
    if voltage_sensor is not None:
        status["voltage"] = {
            "sensor": f"voltage.{voltage_sensor}", "available": False, "error": None
        }
    if not configured_temperatures and voltage_sensor is None:
        return values, None, status

    voltage = None
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(max(0.05, timeout_ms / 1000.0))
    try:
        sock.connect(socket_path)
        devices = _request(sock, "list_devices")
        device_id = _device_id(devices, bus_id)
        if device_id is None:
            raise LactError(f"no unique LACT device matches PCI address {bus_id!r}")
        stats = _request(sock, "device_stats", {"id": device_id})
        if not isinstance(stats, dict):
            raise LactError("LACT device_stats response is not an object")
        temps = stats.get("temps", {})
        if not isinstance(temps, dict):
            temps = {}
        if configured_temperatures and not temps:
            raise LactError("LACT device_stats response has no temperature map")
        for alias, sensor in configured_temperatures.items():
            if sensor not in temps:
                status[alias]["error"] = "configured temperature key was not present in LACT device_stats"
                continue
            value = _temperature_value(temps[sensor])
            values[alias] = value
            status[alias]["available"] = value is not None
            if value is None:
                status[alias]["error"] = "LACT returned an invalid or unsupported temperature value"
        voltage = None
        if voltage_sensor is not None:
            voltage_data = stats.get("voltage")
            raw_voltage = voltage_data.get(voltage_sensor) if isinstance(voltage_data, dict) else None
            voltage = _voltage_value(raw_voltage)
            status["voltage"]["available"] = voltage is not None
            status["voltage"]["source"] = "lact" if voltage is not None else None
            if voltage is None:
                status["voltage"]["error"] = f"LACT voltage sensor {voltage_sensor!r} was unavailable or outside the valid mV range"
    except (OSError, LactError, ValueError) as exc:
        message = f"{type(exc).__name__}: {exc}"
        for item in status.values():
            item["error"] = message
    finally:
        sock.close()
    return values, voltage, status


def read_temperatures(bus_id: str | None, configured: dict[str, str],
                      socket_path: str = DEFAULT_SOCKET, timeout_ms: int = 250
                      ) -> tuple[dict[str, float | None], dict[str, dict]]:
    """Compatibility wrapper for temperature-only diagnostics and callers."""
    values, _voltage, status = read_gpu_sensors(
        bus_id, configured, None, socket_path, timeout_ms
    )
    return values, status
