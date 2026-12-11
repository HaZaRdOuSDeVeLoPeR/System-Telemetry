from __future__ import annotations
import atexit
import ctypes
import fcntl
import os
import re
import struct
import threading
import time
from pathlib import Path
from typing import Any, Callable
from core.models import Metric
from core.registry import register
from core.hwmon import HwmonReader, read_text
from core.discovery import PathDiscoveryCache
from core.metrics import _slug, _unit, _metric

CONTROLLER_RE = re.compile(r"nvme(?P<controller>\d+)")
NAMESPACE_RE = re.compile(r"nvme(?P<controller>\d+)n(?P<namespace>\d+)")
SECTOR_BYTES = 512
GIB_BYTES = 1024 ** 3
TIB_BYTES = 1024 ** 4
IOCTL_NVME_ADMIN_CMD = 0xC0484E41
NVME_ADMIN_GET_LOG_PAGE = 0x02
NVME_NSID_ALL = 0xFFFFFFFF
NVME_LOG_SMART = 0x02
SMART_LOG_SIZE = 512

def parse_block_stat(text: str) -> dict[str, int] | None:
    """Parse Linux block stat fields; all sector counters use 512-byte sectors."""
    parts = text.split()
    if len(parts) < 11:
        return None
    try:
        values = [int(value) for value in parts]
    except ValueError:
        return None
    if any(value < 0 for value in values):
        return None
    result = {
        "reads_completed": values[0],
        "reads_merged": values[1],
        "sectors_read": values[2],
        "read_time_ms": values[3],
        "writes_completed": values[4],
        "writes_merged": values[5],
        "sectors_written": values[6],
        "write_time_ms": values[7],
        "ios_in_progress": values[8],
        "io_time_ms": values[9],
        "weighted_io_time_ms": values[10],
    }
    # Discard and flush statistics were added to the block stat ABI later.
    if len(values) >= 15:
        result.update({
            "discards_completed": values[11],
            "discards_merged": values[12],
            "sectors_discarded": values[13],
            "discard_time_ms": values[14],
        })
    if len(values) >= 17:
        result.update({
            "flushes_completed": values[15],
            "flush_time_ms": values[16],
        })
    return result

def read_integer(path: Path) -> int | None:
    raw = read_text(path)
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 0 else None

def build_admin_command(data_address: int, data_length: int = SMART_LOG_SIZE) -> bytearray:
    """Build the Linux 72-byte struct nvme_admin_cmd for Get Log Page."""
    if data_length <= 0 or data_length % 4:
        raise ValueError("NVMe admin data length must be a positive multiple of four")
    command = bytearray(72)
    # struct nvme_admin_cmd layout through data_len; all pointers are u64.
    struct.pack_into(
        "<BBHIIIQQII", command, 0,
        NVME_ADMIN_GET_LOG_PAGE,  # opcode
        0,                        # flags
        0,                        # reserved
        NVME_NSID_ALL,
        0,                        # cdw2
        0,                        # cdw3
        0,                        # metadata pointer
        data_address,
        0,                        # metadata_len
        data_length,
    )
    numd = data_length // 4 - 1
    cdw10 = (numd << 16) | NVME_LOG_SMART
    struct.pack_into("<I", command, 40, cdw10)
    return command

def parse_smart_log(data: bytes) -> dict[str, int | float]:
    if len(data) < SMART_LOG_SIZE:
        raise ValueError(f"SMART log is truncated: expected 512 bytes, got {len(data)}")

    def u16(offset: int) -> int:
        return int.from_bytes(data[offset:offset + 2], "little")

    def u128(offset: int) -> int:
        return int.from_bytes(data[offset:offset + 16], "little")

    temperature_kelvin = u16(1)
    temperature_c = temperature_kelvin - 273.15 if temperature_kelvin else None
    fields: dict[str, int | float] = {
        "critical_warning": data[0],
        "temperature_kelvin": temperature_kelvin,
        "available_spare_percent": data[3],
        "available_spare_threshold_percent": data[4],
        "percentage_used": data[5],
        "data_units_read": u128(32),
        "data_units_written": u128(48),
        "host_read_commands": u128(64),
        "host_write_commands": u128(80),
        "controller_busy_time_minutes": u128(96),
        "power_cycles": u128(112),
        "power_on_hours": u128(128),
        "unsafe_shutdowns": u128(144),
        "media_errors": u128(160),
        "error_log_entries": u128(176),
    }
    if temperature_c is not None and -273.15 <= temperature_c <= 300:
        fields["temperature_c"] = round(temperature_c, 2)
    # NVMe defines one data unit as 1000 * 512 bytes (decimal 512 kB).
    unit_bytes = 1000 * 512
    for key in ("read", "written"):
        units = int(fields[f"data_units_{key}"])
        total_bytes = units * unit_bytes
        fields[f"data_{key}_bytes"] = total_bytes
        fields[f"data_{key}_gib"] = round(total_bytes / GIB_BYTES, 6)
        fields[f"data_{key}_tib"] = round(total_bytes / TIB_BYTES, 6)
    return fields

def read_controller_smart(
    controller: str,
    device_root: Path = Path("/dev"),
    ioctl_fn: Callable[..., Any] = fcntl.ioctl,
) -> dict[str, int | float]:
    device = device_root / controller
    data = bytearray(SMART_LOG_SIZE)
    data_buffer = (ctypes.c_ubyte * SMART_LOG_SIZE).from_buffer(data)
    command = build_admin_command(ctypes.addressof(data_buffer))
    fd = os.open(device, os.O_RDONLY | os.O_CLOEXEC)
    try:
        ioctl_fn(fd, IOCTL_NVME_ADMIN_CMD, command, True)
    finally:
        os.close(fd)
    result = struct.unpack_from("<I", command, 68)[0]
    if result != 0:
        raise OSError(f"NVMe admin command returned result 0x{result:08x}")
    return parse_smart_log(bytes(data))

class DiskCollector(HwmonReader):
    def __init__(self, sys_root: Path, proc_root: Path, dev_root: Path):
        super().__init__(sys_root)
        self.proc_root = proc_root
        self.dev_root = dev_root
        self.previous_io: dict[str, tuple[dict[str, int], float]] = {}
        self.discovery_cache = PathDiscoveryCache()

    def controllers(self) -> list[Path]:
        root = self.sys_root / "class/nvme"
        return self.discovery_cache.get(
            "nvme_controllers",
            lambda: sorted(
                path for path in root.glob("nvme*")
                if CONTROLLER_RE.fullmatch(path.name) and path.exists()
            ),
        )

    def namespaces(self) -> list[Path]:
        root = self.sys_root / "class/block"
        return self.discovery_cache.get(
            "nvme_namespaces",
            lambda: sorted(
                path for path in root.glob("nvme*n*")
                if NAMESPACE_RE.fullmatch(path.name) and path.exists()
            ),
        )

    @staticmethod
    def controller_id(name: str) -> str | None:
        match = CONTROLLER_RE.fullmatch(name)
        return f"nvme{match.group('controller')}" if match else None

    def controller_info(self) -> list[tuple[str, dict[str, Any], dict[str, str] | None]]:
        records = []
        for controller in self.controllers():
            tags = {"controller": controller.name}
            for source, target in (
                ("model", "model"),
                ("serial", "serial"),
                ("firmware_rev", "firmware_revision"),
                ("state", "state"),
                ("transport", "transport"),
                ("address", "pci_address"),
            ):
                value = read_text(controller / source)
                if value:
                    tags[target] = value
            # Keep identity strings as tags so they remain visible as Prometheus
            # labels; the numeric info field gives the series a value.
            records.append(("nvme_controller_info", {"info": 1}, tags))
        return records

    def namespace_info(self) -> list[tuple[str, dict[str, Any], dict[str, str] | None]]:
        records = []
        for namespace in self.namespaces():
            match = NAMESPACE_RE.fullmatch(namespace.name)
            if not match:
                continue
            controller = f"nvme{match.group('controller')}"
            nsid = match.group("namespace")
            size_sectors = read_integer(namespace / "size")
            fields: dict[str, Any] = {"info": 1, "namespace_id": int(nsid)}
            if size_sectors is not None:
                capacity = size_sectors * SECTOR_BYTES
                fields["capacity_bytes"] = capacity
                fields["capacity_gib"] = round(capacity / GIB_BYTES, 6)
            for source, target in (
                ("logical_block_size", "logical_block_size_bytes"),
                ("physical_block_size", "physical_block_size_bytes"),
                ("minimum_io_size", "minimum_io_size_bytes"),
                ("optimal_io_size", "optimal_io_size_bytes"),
            ):
                value = read_integer(namespace / "queue" / source)
                if value is not None:
                    fields[target] = value
            records.append((
                "nvme_namespace_info", fields,
                {"controller": controller, "device": namespace.name},
            ))
        return records

    def discover_hwmon_chips(self, controller: Path) -> list[Path]:
        return self.discovery_cache.get(
            ("nvme_hwmon_chips", controller.name),
            lambda: self._scan_hwmon_chips(controller),
        )

    def _scan_hwmon_chips(self, controller: Path) -> list[Path]:
        candidates: set[Path] = set()
        for pattern in ("device/hwmon/hwmon*", "hwmon/hwmon*"):
            candidates.update(controller.glob(pattern))
        # Some kernels expose the hwmon device only through /sys/class/hwmon.
        # Associate it by resolved sysfs ancestry, not by unstable hwmon index.
        try:
            controller_real = controller.resolve()
        except OSError:
            controller_real = controller
        for chip in (self.sys_root / "class/hwmon").glob("hwmon*"):
            if read_text(chip / "name") != "nvme":
                continue
            try:
                chip_real = chip.resolve()
                if chip_real.is_relative_to(controller_real):
                    candidates.add(chip)
            except (OSError, ValueError):
                continue
        found_by_realpath: dict[Path, Path] = {}
        for chip in candidates:
            if chip.exists() and read_text(chip / "name") == "nvme":
                try:
                    found_by_realpath[chip.resolve()] = chip
                except OSError:
                    found_by_realpath[chip] = chip
        found = list(found_by_realpath.values())
        if not found:
            controllers = self.controllers()
            global_nvme = [
                chip for chip in (self.sys_root / "class/hwmon").glob("hwmon*")
                if read_text(chip / "name") == "nvme"
            ]
            if len(controllers) == 1 and len(global_nvme) == 1 and controller.name == controllers[0].name:
                found = global_nvme
        return sorted(found)

    def temperature_records(self) -> list[tuple[str, dict[str, Any], dict[str, str] | None]]:
        records = []
        for controller in self.controllers():
            for chip in self.discover_hwmon_chips(controller):
                input_paths = self.discovery_cache.get(
                    ("nvme_temp_inputs", str(chip)),
                    lambda chip=chip: sorted(chip.glob("temp*_input")),
                )
                for input_path in input_paths:
                    index = input_path.name.removeprefix("temp").removesuffix("_input")
                    label = read_text(chip / f"temp{index}_label") or f"Sensor {index}"
                    raw_text = self.read_text(input_path)
                    try:
                        raw = int(raw_text) if raw_text is not None else None
                    except ValueError:
                        raw = None
                    if raw is None:
                        continue
                    temperature = raw / 1000.0
                    if not -20.0 <= temperature <= 150.0:
                        continue
                    records.append((
                        "nvme_temperature", {"temperature_c": temperature},
                        {"controller": controller.name, "sensor": label},
                    ))
        return records

    def io_records(self) -> list[tuple[str, dict[str, Any], dict[str, str] | None]]:
        records = []
        now = time.monotonic()
        active_namespaces = set()
        for namespace in self.namespaces():
            match = NAMESPACE_RE.fullmatch(namespace.name)
            if not match:
                continue
            controller = f"nvme{match.group('controller')}"
            stats_text = self.read_text(namespace / "stat")
            stats = parse_block_stat(stats_text) if stats_text else None
            if stats is None:
                continue
            device = namespace.name
            active_namespaces.add(device)
            fields: dict[str, Any] = {
                "reads_completed": stats["reads_completed"],
                "writes_completed": stats["writes_completed"],
                "read_bytes": stats["sectors_read"] * SECTOR_BYTES,
                "write_bytes": stats["sectors_written"] * SECTOR_BYTES,
                "reads_since_boot_gib": round(stats["sectors_read"] * SECTOR_BYTES / GIB_BYTES, 6),
                "writes_since_boot_gib": round(stats["sectors_written"] * SECTOR_BYTES / GIB_BYTES, 6),
                "read_time_ms": stats["read_time_ms"],
                "write_time_ms": stats["write_time_ms"],
                "ios_in_progress": stats["ios_in_progress"],
                "io_time_ms": stats["io_time_ms"],
                "weighted_io_time_ms": stats["weighted_io_time_ms"],
            }
            for key in (
                "discards_completed", "sectors_discarded", "discard_time_ms",
                "flushes_completed", "flush_time_ms",
            ):
                if key in stats:
                    fields[key] = stats[key]
            previous = self.previous_io.get(device)
            if previous is not None:
                previous_stats, previous_time = previous
                elapsed = now - previous_time
                if elapsed > 0:
                    read_delta = stats["sectors_read"] - previous_stats["sectors_read"]
                    write_delta = stats["sectors_written"] - previous_stats["sectors_written"]
                    busy_delta = stats["io_time_ms"] - previous_stats["io_time_ms"]
                    if read_delta >= 0 and write_delta >= 0:
                        fields["read_bytes_per_second"] = round((read_delta * SECTOR_BYTES / elapsed), 1)
                        fields["write_bytes_per_second"] = round((write_delta * SECTOR_BYTES / elapsed), 1)
                    if busy_delta >= 0:
                        fields["io_utilization_percent"] = min(100.0, busy_delta / (elapsed * 1000.0) * 100.0)
            self.previous_io[device] = (stats, now)
            records.append(("nvme_io", fields, {"controller": controller, "device": device}))
        # Drop baselines for namespaces which disappeared, so reappearance starts cleanly.
        for device in set(self.previous_io) - active_namespaces:
            self.previous_io.pop(device, None)
        return records

    def smart_records(self) -> list[tuple[str, dict[str, Any], dict[str, str] | None]]:
        records = []
        for controller in self.controllers():
            try:
                records.append(("nvme_smart", read_controller_smart(controller.name, self.dev_root), {"controller": controller.name}))
            except (OSError, ValueError):
                continue
        return records

    def collect_metric(self, metric: dict[str, Any]) -> list[tuple[str, dict[str, Any], dict[str, str] | None]]:
        name = metric["name"]
        if name == "nvme_controller_info": return self.controller_info()
        if name == "nvme_namespace_info": return self.namespace_info()
        if name == "nvme_temperature": return self.temperature_records()
        if name == "nvme_io": return self.io_records()
        if name == "nvme_smart": return self.smart_records()
        return []


def _flatten_disk(records: list[tuple[str, dict[str, Any], dict[str, str] | None]]) -> dict[str, Metric]:
    result: dict[str, Metric] = {}
    for measurement, fields, tags in records:
        tags = tags or {}
        if measurement == "nvme_controller_info":
            controller = _slug(tags.get("controller", "unknown"))
            for key, value in tags.items():
                if key != "controller": _metric(result, f"disk.{controller}.{_slug(key)}", value, "sysfs")
            _metric(result, f"disk.{controller}.present", True, "sysfs")
            continue
        if measurement == "nvme_namespace_info":
            device = _slug(tags.get("device", "unknown"))
            for field, value in fields.items():
                if field != "info": _metric(result, f"disk.{device}.{field}", value, "sysfs")
            continue
        if measurement == "nvme_temperature":
            controller = _slug(tags.get("controller", "unknown"))
            sensor = _slug(tags.get("sensor", "temperature"))
            for field, value in fields.items(): _metric(result, f"disk.{controller}.{sensor}_{field}", value, "hwmon")
            continue
        if measurement == "nvme_io":
            device = _slug(tags.get("device", "unknown"))
            for field, value in fields.items(): _metric(result, f"disk.{device}.{field}", value, "sysfs")
            continue
        if measurement == "nvme_smart":
            controller = _slug(tags.get("controller", "unknown"))
            for field, value in fields.items(): _metric(result, f"disk.{controller}.smart.{field}", value, "nvme-ioctl")
            continue
    return result

_STATE: dict[tuple[str, str, str], DiskCollector] = {}
_STATE_LOCK = threading.Lock()

@register("disk.collect_metric")
def collect_disk_metric(settings: dict[str, Any]) -> dict[str, Metric]:
    metric = settings.get("metric")
    if not isinstance(metric, dict):
        raise ValueError("settings.metric must be an object")
    sys_root = Path(settings.get("sys_root", "/sys"))
    proc_root = Path(settings.get("proc_root", "/proc"))
    dev_root = Path(settings.get("dev_root", "/dev"))
    key = (str(sys_root), str(proc_root), str(dev_root))
    with _STATE_LOCK:
        collector = _STATE.get(key)
        if collector is None:
            collector = _STATE[key] = DiskCollector(sys_root, proc_root, dev_root)
    return _flatten_disk(collector.collect_metric(metric))


def _shutdown() -> None:
    with _STATE_LOCK:
        for collector in _STATE.values():
            collector.close()
        _STATE.clear()


atexit.register(_shutdown)
