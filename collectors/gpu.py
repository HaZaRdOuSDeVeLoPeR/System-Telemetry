"""GPU telemetry sourced from the LACT daemon API."""
from __future__ import annotations

import json
import math
import socket
from typing import Any

from .common import metric

DEFAULT_LACT_SOCKET = "/run/lactd.sock"
MIB = 1024.0 * 1024.0


class _LactSession:
    """One LACT Unix-socket connection, reusable for sequential API requests.

    Sessions are deliberately scoped to a single collector invocation. This
    avoids cross-thread socket sharing and makes daemon restarts self-healing:
    the next collection establishes a fresh connection.
    """

    def __init__(self, settings: dict):
        self.socket_path = settings.get("lact_socket", DEFAULT_LACT_SOCKET)
        timeout = max(settings.get("timeout_ms", 2500), 50) / 1000.0
        self.timeout = timeout
        self._socket = None
        self._reader = None

    def __enter__(self):
        try:
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.settimeout(self.timeout)
            self._socket = client
            client.connect(self.socket_path)
            self._reader = client.makefile("rb")
            return self
        except (OSError, TimeoutError) as exc:
            self.close()
            raise RuntimeError(
                f"cannot query LACT daemon at {self.socket_path}: {exc}"
            ) from exc

    def request(self, command: str, args: dict | None = None):
        if self._socket is None or self._reader is None:
            raise RuntimeError("LACT session is not connected")

        request: dict[str, Any] = {"command": command}
        if args is not None:
            request["args"] = args
        payload = json.dumps(request, separators=(",", ":")).encode() + b"\n"

        try:
            self._socket.sendall(payload)
            line = self._reader.readline()
        except (OSError, TimeoutError) as exc:
            self.close()
            raise RuntimeError(
                f"cannot query LACT daemon at {self.socket_path}: {exc}"
            ) from exc

        if not line:
            self.close()
            raise RuntimeError("LACT daemon closed the connection without a response")

        try:
            response = json.loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self.close()
            raise RuntimeError("LACT daemon returned invalid JSON") from exc

        if not isinstance(response, dict) or response.get("status") != "ok":
            detail = (
                response.get("data", "unknown LACT API error")
                if isinstance(response, dict) else response
            )
            raise RuntimeError(f"LACT API request {command!r} failed: {detail}")
        return response.get("data")

    def close(self):
        reader, client = self._reader, self._socket
        self._reader = None
        self._socket = None
        if reader is not None:
            try:
                reader.close()
            except OSError:
                pass
        if client is not None:
            try:
                client.close()
            except OSError:
                pass

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def _lact_request(command: str, args: dict | None, settings: dict):
    """Compatibility helper for a single LACT request."""
    with _LactSession(settings) as session:
        return session.request(command, args)


def _number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(value):
        return value
    return None


def _nested_number(value):
    """Extract numeric sensor values from LACT's flattened enum structures."""
    direct = _number(value)
    if direct is not None:
        return direct
    if isinstance(value, dict):
        for key in ("value", "celsius", "current", "gpu", "temperature"):
            if key in value:
                found = _nested_number(value[key])
                if found is not None:
                    return found
        for child in value.values():
            found = _nested_number(child)
            if found is not None:
                return found
    if isinstance(value, (list, tuple)):
        for child in value:
            found = _nested_number(child)
            if found is not None:
                return found
    return None


def _device_snapshots(settings):
    # Reuse one connection for discovery and every device_stats request.
    # The session is local to this invocation, never shared across workers.
    with _LactSession(settings) as session:
        devices = session.request("list_devices")
        if not isinstance(devices, list):
            raise RuntimeError("LACT list_devices response is not an array")
        snapshots = []
        for device in devices:
            if not isinstance(device, dict) or not isinstance(device.get("id"), str):
                continue
            stats = session.request("device_stats", {"id": device["id"]})
            if not isinstance(stats, dict):
                raise RuntimeError(f"LACT returned invalid device_stats for {device['id']}")
            snapshots.append({
                "id": device["id"],
                "name": device.get("name") or device["id"],
                "device_type": device.get("device_type", "dedicated"),
                "stats": stats,
            })
        return snapshots




def _device_info(session, device_id):
    """Return optional LACT device metadata without making it job-critical."""
    try:
        info = session.request("device_info", {"id": device_id})
    except (RuntimeError, OSError, TimeoutError):
        return {}
    return info if isinstance(info, dict) else {}


def _text_field(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def _primary_device(devices):
    if not devices:
        raise RuntimeError("LACT did not report any GPU devices")
    return next((d for d in devices if str(d.get("device_type", "")).lower() == "dedicated"), devices[0])


def _additional_temperature_values(stats):
    """Return supplementary primary temperature sensors only.

    The main GPU temperature is published as gpu.temperature_c. Keep other
    LACT temperature sensors explicitly marked primary (for example hotspot
    and VRAM temperatures), while excluding per-chip and non-temperature
    clock/voltage sensor detail.
    """
    readings = {}
    temps = stats.get("temps", {})
    if not isinstance(temps, dict):
        return readings

    primary_name = next((
        name for name, entry in temps.items()
        if isinstance(entry, dict) and entry.get("primary") is True
    ), None)
    for name, entry in temps.items():
        if name == primary_name or not isinstance(entry, dict):
            continue
        if entry.get("primary") is not True:
            continue
        value = _nested_number(entry)
        if value is not None:
            readings[str(name)] = {"value": value, "unit": "°C"}
    return readings


def _fan_percent(fan):
    pwm = _number(fan.get("pwm_current")) if isinstance(fan, dict) else None
    pwm_max = _number(fan.get("pwm_max")) if isinstance(fan, dict) else None
    if pwm is None:
        return None
    maximum = pwm_max or 255
    return round((pwm / maximum) * 100.0, 1) if maximum > 0 else None


def collect_dynamic(settings):
    devices = _device_snapshots(settings)
    primary = _primary_device(devices)
    stats = primary["stats"]
    clocks = stats.get("clockspeed", {}) if isinstance(stats.get("clockspeed"), dict) else {}
    vram = stats.get("vram", {}) if isinstance(stats.get("vram"), dict) else {}
    power = stats.get("power", {}) if isinstance(stats.get("power"), dict) else {}
    fan = stats.get("fan", {}) if isinstance(stats.get("fan"), dict) else {}

    primary_temp = None
    raw_temps = stats.get("temps", {})
    if isinstance(raw_temps, dict):
        preferred = next((entry for entry in raw_temps.values()
                          if isinstance(entry, dict) and entry.get("primary") is True), None)
        if preferred is None and raw_temps:
            preferred = next(iter(raw_temps.values()))
        primary_temp = _nested_number(preferred)

    additional_temps = {
        device["id"]: readings
        for device in devices
        if (readings := _additional_temperature_values(device["stats"]))
    }
    used_bytes = _number(vram.get("used"))
    busy = _number(stats.get("busy_percent"))
    fan_rpm = _number(fan.get("speed_current"))
    voltage = _number((stats.get("voltage") or {}).get("gpu")) if isinstance(stats.get("voltage"), dict) else None
    # LACT's current GPU voltage is reported in millivolts by its device stats API.
    power_draw = _number(power.get("current"))
    if power_draw is None:
        power_draw = _number(power.get("average"))

    power_management_mode = stats.get("active_power_mizer_mode")
    if isinstance(power_management_mode, dict):
        power_management_mode = (
            power_management_mode.get("type")
            or power_management_mode.get("value")
        )
    if power_management_mode is not None:
        power_management_mode = str(power_management_mode)

    active_power_states = stats.get("active_power_states")
    core_power_state = (
        active_power_states.get("core")
        if isinstance(active_power_states, dict)
        else None
    )

    performance_state = (
        core_power_state.get("Index")
        if isinstance(core_power_state, dict)
        else None
    )

    return {
        "gpu.temperature_c": metric(primary_temp, "°C"),
        "gpu.utilization_pct": metric(busy, "%"),
        "gpu.vram_used_mib": metric(round(used_bytes / MIB, 2) if used_bytes is not None else None, "MiB"),
        "gpu.core_clock_mhz": metric(_number(clocks.get("gpu_clockspeed")), "MHz"),
        "gpu.memory_clock_mhz": metric(_number(clocks.get("vram_clockspeed")), "MHz"),
        "gpu.power_w": metric(power_draw, "W"),
        "gpu.power_limit_w": metric(_number(power.get("cap_current")), "W"),
        "gpu.memory_utilization_pct": metric(None, "%"),
        "gpu.fan_speed_pct": metric(_fan_percent(fan), "%"),
        "gpu.power_management_mode": metric(power_management_mode, "text"),
        "gpu.performance_state": metric(performance_state, "index"),
        "gpu.encoder_utilization_pct": metric(None, "%"),
        "gpu.decoder_utilization_pct": metric(None, "%"),
        "gpu.fan_speed_rpm": metric(fan_rpm, "RPM"),
        "gpu.voltage_mv": metric(voltage, "mV"),
        "gpu.sensors": metric(additional_temps, "json"),
    }


def collect_static(settings):
    # device_info is only needed for the low-frequency static job. Avoid
    # requesting its large capability payload during every dynamic sample.
    with _LactSession(settings) as session:
        devices = session.request("list_devices")
        if not isinstance(devices, list):
            raise RuntimeError("LACT list_devices response is not an array")

        snapshots = []
        for device in devices:
            if not isinstance(device, dict) or not isinstance(device.get("id"), str):
                continue
            stats = session.request("device_stats", {"id": device["id"]})
            if not isinstance(stats, dict):
                raise RuntimeError(f"LACT returned invalid device_stats for {device['id']}")
            snapshots.append({
                "id": device["id"],
                "name": device.get("name") or device["id"],
                "device_type": device.get("device_type", "dedicated"),
                "stats": stats,
            })

        primary = _primary_device(snapshots)
        info = _device_info(session, primary["id"])

    stats = primary["stats"]
    vram = stats.get("vram", {}) if isinstance(stats.get("vram"), dict) else {}
    power = stats.get("power", {}) if isinstance(stats.get("power"), dict) else {}
    drm = info.get("drm_info", {}) if isinstance(info.get("drm_info"), dict) else {}

    total_bytes = _number(vram.get("total"))
    return {
        "gpu.name": metric(_text_field(primary.get("name")), "text"),
        "gpu.architecture": metric(_text_field(drm.get("family_name")), "text"),
        "gpu.vbios_version": metric(_text_field(info.get("vbios_version")), "text"),
        "gpu.vram_total_mib": metric(round(total_bytes / MIB, 2) if total_bytes is not None else None, "MiB"),
        "gpu.vram_type": metric(_text_field(drm.get("vram_type")), "text"),
        "gpu.vram_vendor": metric(_text_field(drm.get("vram_vendor")), "text"),
        "gpu.power_limit_min_w": metric(_number(power.get("cap_min")), "W"),
        "gpu.power_limit_max_w": metric(_number(power.get("cap_max")), "W"),
        "gpu.power_limit_default_w": metric(_number(power.get("cap_default")), "W"),
    }
