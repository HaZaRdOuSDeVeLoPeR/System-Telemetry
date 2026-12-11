from __future__ import annotations
import ctypes
import errno
import math
import os
import struct
import threading
import time
import atexit
from pathlib import Path
from typing import Any
from core.models import Metric
from core.registry import register
from core.hwmon import HwmonReader, read_text
from core.discovery import PathDiscoveryCache
from core.metrics import _slug, _unit, _metric

RAPHAEL_PM_TABLE_VERSION = 0x00540104
RAPHAEL_PM_TABLE_MIN_SIZE = 0x6A8
PERF_EVENT_READ_FORMAT = (1 << 0) | (1 << 1)
PERF_FLAG_FD_CLOEXEC = 1 << 3
PERF_EVENT_IOC_ENABLE = 0x2400
PERF_EVENT_IOC_DISABLE = 0x2401
PERF_ATTR_SIZE = 128
DRAM_TRANSACTION_BYTES = 64

def crc16_jedec(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc

def decode_ddr5_spd(raw: bytes, slot: str) -> dict[str, Any] | None:
    """Decode conservative DDR5 base/module fields; intentionally no OC profiles."""
    if len(raw) < 512 or raw[2] not in (0x12, 0x13, 0x15):
        return None
    dram_type = {0x12: "DDR5", 0x13: "LPDDR5", 0x15: "LPDDR5X"}[raw[2]]
    module_type = {
        0x01: "RDIMM", 0x02: "UDIMM", 0x03: "SODIMM", 0x04: "LRDIMM",
        0x07: "DDIMM", 0x0A: "CAMM2", 0x0B: "CUDIMM", 0x0C: "CSODIMM",
    }.get(raw[3] & 0x0F, "DIMM")
    density_gbit = {1: 4, 2: 8, 3: 12, 4: 16, 5: 24, 6: 32, 7: 48, 8: 64}.get(raw[4] & 0x1F)
    io_width = 4 << ((raw[6] >> 5) & 0x07)
    ranks = ((raw[234] >> 3) & 0x07) + 1
    subchannels = 1 << ((raw[235] >> 5) & 0x03)
    channel_bus_width = 8 << (raw[235] & 0x07)
    capacity_gib = None
    if density_gbit and io_width and channel_bus_width >= io_width:
        capacity_gib = int((density_gbit / 8) * (channel_bus_width / io_width) * subchannels * ranks)
    expected_crc = int.from_bytes(raw[510:512], "little")
    actual_crc = crc16_jedec(raw[:510])
    part_number = raw[521:551].decode("ascii", errors="replace").strip("\x00 ") if len(raw) >= 551 else ""
    manufacturer = f"JEDEC 0x{raw[512]:02X}{raw[513]:02X}" if len(raw) >= 514 else None
    bank_groups = {0: 1, 1: 2, 2: 4, 3: 8}.get((raw[7] >> 5) & 0x07)
    return {
        "slot": slot, "dram_type": dram_type, "module_type": module_type,
        "capacity_gib": capacity_gib, "ranks": ranks, "bank_groups": bank_groups,
        "manufacturer_code": manufacturer, "part_number": part_number,
        "crc_valid": expected_crc == actual_crc,
    }

def parse_meminfo(path: Path, reader=read_text) -> dict[str, int]:
    values: dict[str, int] = {}
    text = reader(path)
    if text is None:
        return values
    lines = text.splitlines()
    for line in lines:
        if ":" not in line:
            continue
        key, raw = line.split(":", 1)
        parts = raw.split()
        if not parts:
            continue
        try:
            value = int(parts[0])
        except ValueError:
            continue
        # Linux meminfo values with a kB suffix are KiB. Normalize to bytes.
        values[key] = value * 1024 if len(parts) > 1 and parts[1] == "kB" else value
    return values

def parse_key_values(path: Path, reader=read_text) -> dict[str, int]:
    values: dict[str, int] = {}
    text = reader(path)
    if text is None:
        return values
    lines = text.splitlines()
    for line in lines:
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            values[parts[0]] = int(parts[1])
        except ValueError:
            continue
    return values

def parse_psi(path: Path, reader=read_text) -> list[tuple[str, dict[str, float | int], dict[str, str] | None]]:
    output = []
    text = reader(path)
    if text is None:
        return output
    lines = text.splitlines()
    for line in lines:
        parts = line.split()
        if not parts or parts[0] not in ("some", "full"):
            continue
        fields: dict[str, float | int] = {}
        for item in parts[1:]:
            if "=" not in item:
                continue
            key, value = item.split("=", 1)
            try:
                fields[f"{key}_us" if key == "total" else f"avg{key[3:]}" if key.startswith("avg") else key] = int(value) if key == "total" else float(value)
            except ValueError:
                pass
        if fields:
            output.append(("memory_pressure", fields, {"scope": parts[0]}))
    return output

def _bits(value: int, high: int, low: int) -> int:
    return (value >> low) & ((1 << (high - low + 1)) - 1)

def read_raphael_umc(read_smn: Any) -> list[tuple[str, dict[str, Any], dict[str, str]]]:
    """Read active Raphael DDR5 UMC channels; failed registers stay unavailable."""
    output = []

    def optional_read(address: int) -> int | None:
        try:
            value = read_smn(address)
        except OSError:
            return None
        return None if value == 0xFFFFFFFF else value

    for channel in range(12):
        base = channel << 20
        try:
            probe = read_smn(base | 0x50DF0)
            if (probe & (1 << 19)) != 0:
                continue
            cs_cfg = [read_smn(base | (0x50000 + cs * 4)) for cs in range(4)]
            if not any(value & 1 for value in cs_cfg):
                continue
            cfg = read_smn(base | 0x50100)
            if (cfg & 0x03) not in (1, 3):
                continue  # DDR5 / LPDDR5 family only in this first version.
            pstate_raw = read_smn(base | 0x50D6C)
            pstate = pstate_raw & 0x07
            if pstate > 3:
                pstate = 0
            elif pstate > 0:
                # A nonzero P-state is valid only when its remapped timing
                # register is populated. Otherwise decode the default P0.
                remapped = read_smn(base | (0x50200 + pstate * 0x100))
                if remapped in (0, 0xFFFFFFFF) or (remapped & 0xFFFF) == 0:
                    pstate = 0
            offset = pstate * 0x100
            r200 = read_smn(base | (0x50200 + offset))
            mclk = float(_bits(r200, 15, 0))
            if not (100.0 <= mclk <= 10000.0):
                continue
            r204 = read_smn(base | (0x50204 + offset))
            r208 = read_smn(base | (0x50208 + offset))
            r20c = read_smn(base | (0x5020C + offset))
            r210 = read_smn(base | (0x50210 + offset))
            r214 = read_smn(base | (0x50214 + offset))
            r218 = read_smn(base | (0x50218 + offset))
            r220 = read_smn(base | (0x50220 + offset))
            r224 = read_smn(base | (0x50224 + offset))
            r228 = read_smn(base | (0x50228 + offset))
            r230 = read_smn(base | (0x50230 + offset))
            r234 = read_smn(base | (0x50234 + offset))
            # PHY/Nitro registers are supplementary; their absence must not
            # invalidate otherwise complete primary/secondary timing data.
            r250: int|Any = optional_read(base | (0x50250 + offset))
            r254: int|Any = optional_read(base | (0x50254 + offset))
            r258: int|Any = optional_read(base | (0x50258 + offset))
            r12c = read_smn(base | 0x5012C)
            dram_code = cfg & 0x03
            wck_mode = _bits(r200, 27, 26)
            rate_multiplier = 8 if dram_code == 3 and wck_mode == 2 else 4 if dram_code == 3 and wck_mode == 1 else 2
            fields: dict[str, Any] = {
                "mclk_mhz": mclk, "data_rate_mts": int(mclk * rate_multiplier),
                "ecc_enabled": bool(cfg & (1 << 12)), "cmd_2t": bool(r200 & (1 << 17)),
                "gear_down_mode": bool(r200 & (1 << 18)), "tcl": _bits(r204, 5, 0),
                "tras": _bits(r204, 14, 8), "trcd_rd": _bits(r204, 21, 16),
                "trcd_wr": _bits(r204, 29, 24), "trc": _bits(r208, 7, 0),
                "trp": _bits(r208, 21, 16), "trrds": _bits(r20c, 4, 0),
                "trrdl": _bits(r20c, 12, 8), "trtp": _bits(r20c, 28, 24),
                "tfaw": _bits(r210, 7, 0), "tcwl": _bits(r214, 5, 0),
                "twtrs": _bits(r214, 12, 8), "twtrl": _bits(r214, 22, 16),
                "twr": _bits(r218, 7, 0), "trefi": _bits(r230, 15, 0),
                "trdrdscl": _bits(r220, 29, 24), "trdrdsc": _bits(r220, 19, 16),
                "trdrdsd": _bits(r220, 11, 8), "trdrddd": _bits(r220, 3, 0),
                "twrwrscl": _bits(r224, 29, 24), "twrwrsc": _bits(r224, 19, 16),
                "twrwrsd": _bits(r224, 11, 8), "twrwrdd": _bits(r224, 3, 0),
                "twrrd": _bits(r228, 3, 0), "trdwr": _bits(r228, 13, 8),
                "tmrd": _bits(r234, 5, 0), "tmod": _bits(r234, 13, 8),
                "tmrd_pda": _bits(r234, 21, 16), "tmod_pda": _bits(r234, 29, 24),
                "tstagsb": _bits(r250, 8, 0), "tstag": _bits(r250, 26, 16),
                "txp": _bits(r254, 5, 0), "tcacsh": _bits(r254, 13, 8),
                "tcpded": _bits(r254, 20, 16), "tcke": _bits(r254, 28, 24),
                "rddata_en": _bits(r258, 6, 0), "tphywrl": _bits(r258, 15, 8),
                "tphyrdl": _bits(r258, 23, 16), "tphywrd": _bits(r258, 26, 24),
                "power_down_enabled": bool(r12c & (1 << 28)),
                "refresh_mode_code": _bits(r12c, 18, 16),
                "bank_group_swap": bool(read_smn(base | 0x500D0) & 0x3F000000),
                "bank_group_swap_alt": bool(read_smn(base | 0x500D4) & 0x00000F00),
            }
            # Supplementary fields are included only when their source register
            # is readable; failure does not discard the channel's core timings.
            if r250 is not None:
                fields["tstagsb"] = _bits(r250, 8, 0)
                fields["tstag"] = _bits(r250, 26, 16)
            if r254 is not None:
                fields.update({
                    "txp": _bits(r254, 5, 0), "tcacsh": _bits(r254, 13, 8),
                    "tcpded": _bits(r254, 20, 16), "tcke": _bits(r254, 28, 24),
                })
            if r258 is not None:
                fields.update({
                    "rddata_en": _bits(r258, 6, 0), "tphywrl": _bits(r258, 15, 8),
                    "tphyrdl": _bits(r258, 23, 16), "tphywrd": _bits(r258, 26, 24),
                })
            bgs = optional_read(base | 0x500D0)
            bgs_alt = optional_read(base | 0x500D4)
            if bgs is not None:
                fields["bank_group_swap"] = bool(bgs & 0x3F000000)
            if bgs_alt is not None:
                fields["bank_group_swap_alt"] = bool(bgs_alt & 0x00000F00)
            # Refresh timings are supplementary to the primary/secondary set.
            # Keep the channel if an individual chip-select read is unavailable.
            refresh_values: list[tuple[int, int, int | None, int | None]] = []
            for cs, cs_value in enumerate(cs_cfg):
                if not (cs_value & 1):
                    continue
                rfc = optional_read(base | (0x50260 + cs * 4 + offset))
                rfcsb = optional_read(base | (0x502C0 + cs * 4 + offset))
                if rfc is None:
                    continue
                trfc1 = _bits(rfc, 15, 0)
                trfc2 = _bits(rfc, 31, 16)
                trfcsb = _bits(rfcsb, 10, 0) if rfcsb is not None else None
                trefsbrd = _bits(rfcsb, 23, 16) if rfcsb is not None else None
                fields[f"cs{cs}_trfc1"] = trfc1
                fields[f"cs{cs}_trfc2"] = trfc2
                if rfcsb is not None:
                    fields[f"cs{cs}_trfcsb"] = trfcsb
                    fields[f"cs{cs}_trefsbrd"] = trefsbrd
                refresh_values.append((trfc1, trfc2, trfcsb, trefsbrd))
            if refresh_values:
                fields["trfc1"], fields["trfc2"], trfcsb, _ = refresh_values[0]
                fields["trfc1_ns"] = fields["trfc1"] * 1000.0 / mclk
                if trfcsb is not None:
                    fields["trfcsb"] = trfcsb
            # These per-bank timings are optional on some controller revisions;
            # zero is treated as unavailable rather than a real zero-cycle value.
            trc_pb = _bits(r208, 15, 8)
            trp_pb = _bits(r208, 29, 24)
            if trc_pb > 0:
                fields["trc_pb"] = trc_pb
            if trp_pb > 0:
                fields["trp_pb"] = trp_pb
            if mclk > 0:
                fields["trefi_ns"] = fields["trefi"] * 1000.0 / mclk
            output.append(("memory_controller", fields, {"channel": str(channel)}))
        except OSError:
            # A channel with any failed required register is omitted rather than
            # publishing zero-filled or partially decoded timings.
            continue
    return output

def parse_perf_format(specification: str) -> tuple[str, list[tuple[int, int]]]:
    """Parse one Linux perf PMU format descriptor, e.g. config:0-7."""
    if ":" not in specification:
        raise ValueError(f"invalid perf format descriptor: {specification!r}")
    register, bit_spec = specification.strip().split(":", 1)
    if register not in ("config", "config1", "config2"):
        raise ValueError(f"unsupported perf format register: {register!r}")
    bits: list[tuple[int, int]] = []
    for item in bit_spec.split(","):
        parts = item.split("-")
        if len(parts) == 1:
            low = high = int(parts[0], 10)
        elif len(parts) == 2:
            low, high = (int(part, 10) for part in parts)
        else:
            raise ValueError(f"invalid perf bit range: {item!r}")
        if low < 0 or high < low or high >= 64:
            raise ValueError(f"perf bit range out of bounds: {item!r}")
        bits.append((low, high))
    return register, bits

def encode_perf_event(formats: dict[str, str], event: int, rdwrmask: int) -> tuple[int, int, int]:
    """Encode AMD UMC event selectors using the PMU's own sysfs bit layout."""
    values = {"event": event, "rdwrmask": rdwrmask}
    registers = {"config": 0, "config1": 0, "config2": 0}
    for field, value in values.items():
        if field not in formats:
            raise ValueError(f"AMD UMC PMU does not expose required {field!r} format")
        register, ranges = parse_perf_format(formats[field])
        remaining = value
        source_shift = 0
        for low, high in ranges:
            width = high - low + 1
            mask = (1 << width) - 1
            registers[register] |= (remaining & mask) << low
            remaining >>= width
            source_shift += width
        if remaining:
            raise ValueError(f"value for perf field {field!r} exceeds its format width")
    return registers["config"], registers["config1"], registers["config2"]

def calculate_counter_bandwidth(
    previous: tuple[int, int, int] | None,
    current: tuple[int, int, int],
    elapsed_seconds: float,
    transaction_bytes: int = DRAM_TRANSACTION_BYTES,
) -> float | None:
    """Return GB/s from (count, enabled_ns, running_ns) perf read tuples."""
    if previous is None or elapsed_seconds <= 0:
        return None
    old_count, old_enabled, old_running = previous
    count, enabled, running = current
    count_delta = count - old_count
    enabled_delta = enabled - old_enabled
    running_delta = running - old_running
    if count_delta < 0 or enabled_delta <= 0 or running_delta <= 0:
        return None
    scaled_count = count_delta * enabled_delta / running_delta
    return scaled_count * transaction_bytes / elapsed_seconds / 1_000_000_000.0

class ReadOnlyRyzenSMU:
    """Read SMN registers through the driver's binary sysfs interface.

    Match the driver's documented userspace protocol: open/write/close the
    32-bit address request, then independently open/read/close the 32-bit
    result. A single process-wide lock protects the driver's global result
    slot from concurrent transactions issued by this process.
    """

    _transaction_lock = threading.Lock()

    def __init__(self, smn_attribute: Path):
        self.smn_attribute = smn_attribute

    def __enter__(self) -> "ReadOnlyRyzenSMU":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def read_smn(self, address: int) -> int:
        request = struct.pack("<I", address)
        with self._transaction_lock:
            write_fd = os.open(self.smn_attribute, os.O_WRONLY | os.O_CLOEXEC)
            try:
                written = os.write(write_fd, request)
                if written != len(request):
                    raise OSError(errno.EIO, f"short SMN address write at 0x{address:08X}")
            finally:
                os.close(write_fd)

            read_fd = os.open(self.smn_attribute, os.O_RDONLY | os.O_CLOEXEC)
            try:
                response = os.read(read_fd, 4)
                if len(response) != 4:
                    raise OSError(errno.EIO, f"short SMN response at 0x{address:08X}")
            finally:
                os.close(read_fd)

        value = struct.unpack("<I", response)[0]
        if value == 0xFFFFFFFF:
            raise OSError(errno.EIO, f"invalid SMN value at 0x{address:08X}")
        return value

class UMCBandwidthCounters:
    def __init__(self, sys_root: Path, event: int = 0x0A, transaction_bytes: int = DRAM_TRANSACTION_BYTES):
        self.sys_root = sys_root
        self.event = event
        self.transaction_bytes = transaction_bytes
        self.lock = threading.Lock()
        self.counters: dict[tuple[str, str], int] = {}
        self.previous: dict[tuple[str, str], tuple[int, int, int]] = {}
        self.previous_at: float | None = None
        self.retry_at = 0.0
        self.libc = ctypes.CDLL(None, use_errno=True)
        self.syscall_number = {"x86_64": 298, "aarch64": 241, "i386": 336}.get(os.uname().machine)

    @staticmethod
    def _parse_cpu_list(value: str) -> list[int]:
        cpus: list[int] = []
        for item in value.split(","):
            if not item:
                continue
            if "-" in item:
                first, last = (int(part) for part in item.split("-", 1))
                cpus.extend(range(first, last + 1))
            else:
                cpus.append(int(item))
        return cpus

    def _open_event(self, pmu_type: int, cpu: int, config: int, config1: int, config2: int) -> int:
        if self.syscall_number is None:
            raise OSError(errno.ENOSYS, "perf_event_open syscall number is unknown on this architecture")
        # struct perf_event_attr; fields through config2 occupy the first 72 bytes.
        attr = bytearray(PERF_ATTR_SIZE)
        struct.pack_into("<IIQQQQQIIQQ", attr, 0,
                         pmu_type, PERF_ATTR_SIZE, config, 0, 0, PERF_EVENT_READ_FORMAT,
                         0, 0, 0, config1, config2)
        buffer = (ctypes.c_ubyte * len(attr)).from_buffer(attr)
        result = self.libc.syscall(
            ctypes.c_long(self.syscall_number), ctypes.byref(buffer),
            ctypes.c_int(-1), ctypes.c_int(cpu), ctypes.c_int(-1),
            ctypes.c_ulong(PERF_FLAG_FD_CLOEXEC),
        )
        fd = int(result)
        if fd < 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
        return fd

    def _discover_and_open(self) -> None:
        pmu_root = self.sys_root / "bus/event_source/devices"
        online_text = read_text(self.sys_root / "devices/system/cpu/online") or "0"
        online = set(self._parse_cpu_list(online_text))
        opened: dict[tuple[str, str], int] = {}
        try:
            for pmu in sorted(pmu_root.glob("amd_umc_*")):
                try:
                    pmu_type = int((pmu / "type").read_text().strip())
                    cpu_mask = self._parse_cpu_list((pmu / "cpumask").read_text().strip())
                    cpu_candidates = [cpu for cpu in cpu_mask if cpu in online]
                    if not cpu_candidates:
                        continue
                    formats = {
                        field: (pmu / "format" / field).read_text(encoding="ascii").strip()
                        for field in ("event", "rdwrmask")
                    }
                    cpu = cpu_candidates[0]
                    for direction, mask in (("read", 0x01), ("write", 0x02)):
                        config, config1, config2 = encode_perf_event(formats, self.event, mask)
                        fd = self._open_event(pmu_type, cpu, config, config1, config2)
                        opened[(pmu.name, direction)] = fd
                except (OSError, ValueError) as exc:
                    # Keep working channels, but do not retain a half-open PMU.
                    for key in [key for key in opened if key[0] == pmu.name]:
                        os.close(opened.pop(key))
                    continue
            if not opened:
                raise OSError(errno.ENODEV, "no accessible AMD UMC read/write perf counters")
        except Exception:
            for fd in opened.values():
                os.close(fd)
            raise
        self.counters = opened

    def _read_counter(self, fd: int) -> tuple[int, int, int]:
        raw = os.read(fd, 24)
        if len(raw) != 24:
            raise OSError(errno.EIO, "short read from AMD UMC perf counter")
        return struct.unpack("<QQQ", raw)

    def sample(self) -> dict[str, float]:
        with self.lock:
            now = time.monotonic()
            if not self.counters:
                if now < self.retry_at:
                    return {}
                try:
                    self._discover_and_open()
                except OSError:
                    self.retry_at = now + 30.0
                    return {}
            elapsed = None if self.previous_at is None else now - self.previous_at
            current: dict[tuple[str, str], tuple[int, int, int]] = {}
            for key, fd in list(self.counters.items()):
                try:
                    current[key] = self._read_counter(fd)
                except OSError:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    self.counters.pop(key, None)
            fields: dict[str, float] = {}
            if elapsed is not None and elapsed > 0:
                for direction, field in (("read", "dram_read_bandwidth_gb_per_s"),
                                         ("write", "dram_write_bandwidth_gb_per_s")):
                    total = 0.0
                    valid = False
                    for key, sample in current.items():
                        if key[1] != direction:
                            continue
                        rate = calculate_counter_bandwidth(
                            self.previous.get(key), sample, elapsed, self.transaction_bytes
                        )
                        if rate is not None:
                            total += rate
                            valid = True
                    if valid:
                        fields[field] = total
            self.previous = current
            self.previous_at = now
            return fields

    def close(self) -> None:
        with self.lock:
            for fd in self.counters.values():
                try:
                    os.close(fd)
                except OSError:
                    pass
            self.counters.clear()
            self.previous.clear()
            self.previous_at = None

class MemoryCollector(HwmonReader):
    def __init__(self, sys_root: Path, proc_root: Path):
        super().__init__(sys_root)
        self.proc_root = proc_root
        self.previous_vmstat: dict[str, int] = {}
        self.umc_bandwidth = UMCBandwidthCounters(sys_root)
        self.discovery_cache = PathDiscoveryCache()

    def discover_spd_devices(self) -> list[Path]:
        root = self.sys_root / "bus/i2c/devices"

        def discover() -> list[Path]:
            found = []
            for device in sorted(root.glob("*-*")):
                eeprom = device / "eeprom"
                if not eeprom.is_file():
                    continue
                name = read_text(device / "name")
                if name not in (None, "spd5118", "ee1004") and not (device / "driver/spd5118").exists():
                    continue
                found.append(eeprom)
            return found

        # Cache the eeprom paths rather than only device directories so removal
        # of the attribute invalidates the entry immediately.
        return [
            eeprom.parent
            for eeprom in self.discovery_cache.get("spd_eeproms", discover)
        ]

    def spd_records(self) -> list[tuple[str, dict[str, Any], dict[str, str] | None]]:
        records = []
        for device in self.discover_spd_devices():
            try:
                raw = (device / "eeprom").read_bytes()
            except OSError:
                continue
            module = decode_ddr5_spd(raw, device.name)
            if not module:
                continue
            tags = {"slot": module["slot"], "dram_type": module["dram_type"], "module_type": module["module_type"]}
            if module.get("manufacturer_code"):
                tags["manufacturer_code"] = module["manufacturer_code"]
            if module.get("part_number"):
                tags["part_number"] = module["part_number"]
            fields = {"info": 1, "ranks": module["ranks"], "crc_valid": module["crc_valid"]}
            if module["capacity_gib"] is not None:
                fields["capacity_gib"] = module["capacity_gib"]
            if module["bank_groups"] is not None:
                fields["bank_groups"] = module["bank_groups"]
            records.append(("memory_dimm_info", fields, tags))
        return records

    def dimm_temperature_records(self) -> list[tuple[str, dict[str, Any], dict[str, str] | None]]:
        records = []
        for device in self.discover_spd_devices():
            temp_inputs = self.discovery_cache.get(
                ("spd_temp_inputs", device.name),
                lambda device=device: sorted((device / "hwmon").glob("hwmon*/temp1_input")),
            )
            for temp_input in temp_inputs:
                raw_temp = self.read_text(temp_input)
                if raw_temp is None:
                    continue
                try:
                    temperature = int(raw_temp) / 1000.0
                except ValueError:
                    continue
                if -20.0 <= temperature <= 125.0:
                    records.append(("memory_dimm_temperature", {"temperature_c": temperature}, {"slot": device.name}))
                break
        return records

    def pm_table_fields(self, requested_fields: list[str] | set[str] | None = None) -> dict[str, float | int]:
        """Read selected PM-table fields, avoiding the table read for metadata-only jobs."""
        metadata_fields = {"pm_table_version", "pm_table_size_bytes"}
        dynamic_offsets = {
            "vddcr_soc_v": 0x0D0,
            "vddcr_misc_v": 0x0E4,
            "fclk_mhz": 0x118,
            "uclk_mhz": 0x128,
            "mclk_mhz": 0x138,
            "cldo_vddp_v": 0x430,
        }
        requested = None if requested_fields is None else set(requested_fields)
        include_metadata = requested is None or bool(requested & metadata_fields)
        selected_dynamic = (
            set(dynamic_offsets)
            if requested is None
            else requested & dynamic_offsets.keys()
        )
        if not include_metadata and not selected_dynamic:
            return {}

        driver = self.sys_root / "kernel/ryzen_smu_drv"
        try:
            version_raw = (driver / "pm_table_version").read_bytes()
            size_raw = (driver / "pm_table_size").read_bytes()
            version = int.from_bytes(version_raw[:4], "little")
            size = int.from_bytes(size_raw[:8], "little")
        except (OSError, ValueError):
            return {}
        if version != RAPHAEL_PM_TABLE_VERSION or size < RAPHAEL_PM_TABLE_MIN_SIZE:
            return {}

        fields: dict[str, float | int] = {}
        if include_metadata:
            fields.update({"pm_table_version": version, "pm_table_size_bytes": size})
        if not selected_dynamic:
            return fields

        try:
            table = (driver / "pm_table").read_bytes()
        except OSError:
            return fields
        if len(table) < RAPHAEL_PM_TABLE_MIN_SIZE:
            return fields
        for name in selected_dynamic:
            value = struct.unpack_from("<f", table, dynamic_offsets[name])[0]
            if math.isfinite(value) and value > 0:
                fields[name] = value
        return fields

    def collect_metric(self, metric: dict[str, Any]) -> list[tuple[str, dict[str, Any], dict[str, str] | None]]:
        name = metric["name"]
        if name == "memory_usage":
            values = parse_meminfo(self.proc_root / "meminfo", self.read_text)
            fields = {out: values[src] for out, src in metric.get("fields", {}).items() if src in values}
            # This is a derived value, not a kernel-provided meminfo field.
            # Derive it from the same sample as total/free to avoid temporal skew.
            if "MemTotal" in values and "MemFree" in values:
                fields["usage_bytes"] = values["MemTotal"] - values["MemAvailable"]
            return [(name, fields, None)] if fields else []
        if name == "memory_vmstat":
            values = parse_key_values(self.proc_root / "vmstat", self.read_text)
            fields = {field: values[field] for field in metric.get("fields", []) if field in values}
            return [(name, fields, None)] if fields else []
        if name == "memory_pressure":
            return parse_psi(self.proc_root / "pressure/memory", self.read_text)
        if name == "memory_swap":
            values = parse_meminfo(self.proc_root / "meminfo", self.read_text)
            fields = {out: values[src] for out, src in metric.get("fields", {}).items() if src in values}
            return [(name, fields, None)] if fields else []
        if name == "memory_static":
            return self.spd_records()
        if name == "memory_dimm_temperature":
            return self.dimm_temperature_records()
        if name == "memory_voltage":
            values = {}
            for sensor in metric.get("sensors", []):
                value = self.hwmon_value(sensor["chip"], sensor["label"])
                if value is not None:
                    values[sensor["field"]] = value * float(sensor.get("scale", 1.0))
            return [(name, values, None)] if values else []
        if name == "memory_bandwidth":
            fields = self.umc_bandwidth.sample()
            return [(name, fields, None)] if fields else []
        if name == "memory_controller":
            output = []
            driver = self.sys_root / "kernel/ryzen_smu_drv"
            smn_attribute = driver / "smn"
            codename = read_text(driver / "codename")
            if smn_attribute.exists() and codename == "20":  # Raphael; register/layout support is generation-specific.
                try:
                    with ReadOnlyRyzenSMU(smn_attribute) as smu:
                        output.extend(read_raphael_umc(smu.read_smn))
                except OSError:
                    pass
            # Preserve the complete original controller snapshot. The separate
            # voltage_clock job refreshes the six dynamic fields every 3 seconds;
            # this hourly publication intentionally includes them as well.
            pm_fields = self.pm_table_fields()
            if pm_fields:
                output.append(("memory_controller_clocks", pm_fields, None))
            return output
        if name == "memory_controller_clocks":
            # This separate job reads only the configured dynamic PM-table fields.
            fields = self.pm_table_fields(metric.get("fields", []))
            return [(name, fields, None)] if fields else []
        return []

    def close(self) -> None:
        self.umc_bandwidth.close()
        super().close()


def _flatten_memory(records: list[tuple[str, dict[str, Any], dict[str, str] | None]]) -> dict[str, Metric]:
    result: dict[str, Metric] = {}
    for measurement, fields, tags in records:
        tags = tags or {}
        if measurement == "memory_pressure":
            group = _slug(tags.get("scope", "unknown"))
            for field, value in fields.items(): _metric(result, f"memory.pressure.{group}.{field}", value, "procfs")
            continue
        if measurement == "memory_dimm_info":
            slot = _slug(tags.get("slot", "unknown"))
            for key, value in tags.items():
                if key != "slot": _metric(result, f"memory.dimm.{slot}.{_slug(key)}", value, "spd5118")
            for field, value in fields.items(): _metric(result, f"memory.dimm.{slot}.{_slug(field)}", value, "spd5118")
            continue
        if measurement == "memory_dimm_temperature":
            slot = _slug(tags.get("slot", "unknown"))
            for field, value in fields.items(): _metric(result, f"memory.dimm.{slot}.{field}", value, "hwmon")
            continue
        if measurement == "memory_controller":
            channel = _slug(tags.get("channel", "unknown"))
            for field, value in fields.items(): _metric(result, f"memory.controller.channel{channel}.{field}", value, "ryzen_smu")
            continue
        if measurement == "memory_controller_clocks":
            for field, value in fields.items(): _metric(result, f"memory.controller.clocks.{field}", value, "ryzen_smu-pm-table")
            continue
        if measurement == "memory_voltage":
            for field, value in fields.items(): _metric(result, f"memory.voltage.{field}", value, "hwmon")
            continue
        if measurement == "memory_bandwidth":
            for field, value in fields.items(): _metric(result, f"memory.bandwidth.{field}", value, "perf_event")
            continue
        group = {"memory_usage": "ram", "memory_swap": "swap", "memory_vmstat": "vmstat"}.get(measurement, _slug(measurement.removeprefix("memory_")))
        for field, value in fields.items(): _metric(result, f"memory.{group}.{field}", value, "procfs")
    return result

_STATE: dict[tuple[str, str], MemoryCollector] = {}
_STATE_LOCK = threading.Lock()

@register("memory.collect_metric")
def collect_memory_metric(settings: dict[str, Any]) -> dict[str, Metric]:
    metric = settings.get("metric")
    if not isinstance(metric, dict):
        raise ValueError("settings.metric must be an object")
    sys_root = Path(settings.get("sys_root", "/sys"))
    proc_root = Path(settings.get("proc_root", "/proc"))
    key = (str(sys_root), str(proc_root))
    with _STATE_LOCK:
        collector = _STATE.get(key)
        if collector is None:
            collector = _STATE[key] = MemoryCollector(sys_root, proc_root)
        if metric.get("name") == "memory_bandwidth":
            event = int(metric.get("event", 0x0A))
            transaction_bytes = int(metric.get("transaction_bytes", 64))
            if collector.umc_bandwidth.event != event or collector.umc_bandwidth.transaction_bytes != transaction_bytes:
                collector.umc_bandwidth.close()
                collector.umc_bandwidth.event = event
                collector.umc_bandwidth.transaction_bytes = transaction_bytes
    return _flatten_memory(collector.collect_metric(metric))


def _shutdown() -> None:
    with _STATE_LOCK:
        for collector in _STATE.values():
            collector.close()
        _STATE.clear()


atexit.register(_shutdown)
