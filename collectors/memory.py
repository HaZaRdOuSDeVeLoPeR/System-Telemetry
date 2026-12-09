"""Linux RAM, swap, memory-pressure and zram telemetry."""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from helpers.common import metric
from .sensors import flatten_readings, read_sensor_snapshot

_MEMINFO_PATH = Path('/proc/meminfo')
_PRESSURE_PATH = Path('/proc/pressure/memory')
_ZRAM_ROOT = Path('/sys/block')
_MIB = 1024 * 1024


def _read_meminfo(path=_MEMINFO_PATH):
    """Read /proc/meminfo values as bytes, ignoring malformed entries."""
    values = {}
    lines = Path(path).read_text().splitlines()
    for line in lines:
        if ':' not in line:
            continue
        key, raw_value = line.split(':', 1)
        match = re.fullmatch(r'\s*(\d+)\s*(kB)?\s*', raw_value)
        if not match:
            continue
        value = int(match.group(1))
        values[key] = value * 1024 if match.group(2) else value
    return values


def _mib(value):
    return round(value / _MIB, 1)


def _pct(numerator, denominator):
    return round(numerator / denominator * 100, 1) if denominator else None


def _read_pressure(path=_PRESSURE_PATH):
    """Read memory PSI averages (percent) and cumulative stall time (us)."""
    result = {}
    for line in Path(path).read_text().splitlines():
        parts = line.split()
        if not parts or parts[0] not in ('some', 'full'):
            continue
        fields = {}
        for item in parts[1:]:
            if '=' not in item:
                continue
            key, value = item.split('=', 1)
            try:
                fields[key] = float(value) if key.startswith('avg') else int(value)
            except ValueError:
                continue
        if all(key in fields for key in ('avg10', 'avg60', 'avg300', 'total')):
            result[parts[0]] = fields
    return result


def _read_zram_device(device):
    """Read one zram device's capacity and mm_stat byte counters."""
    device = Path(device)
    disksize = int((device / 'disksize').read_text().strip())
    fields = (device / 'mm_stat').read_text().split()
    if len(fields) < 4:
        raise ValueError(f'{device.name}/mm_stat contains fewer than four fields')
    return {
        'disksize': disksize,
        'original': int(fields[0]),
        'compressed': int(fields[1]),
        'memory_used': int(fields[2]),
        'memory_limit': int(fields[3]),
    }


def _collect_zram(root=_ZRAM_ROOT):
    """Discover readable numeric zram devices; ignore disappearing devices."""
    devices = {}
    for device in Path(root).glob('zram[0-9]*'):
        if not re.fullmatch(r'zram\d+', device.name):
            continue
        try:
            devices[device.name] = _read_zram_device(device)
        except (OSError, ValueError):
            continue
    return devices


def _collect_configured_temperature_sensor(configured, timeout_ms):
    """Read the exact configured RAM temperature identifier from lm-sensors."""
    sensor_id = configured.get('temperature')
    if sensor_id is None:
        return None, {}

    value = None
    error = None
    try:
        readings = flatten_readings(read_sensor_snapshot({'timeout_ms': timeout_ms}))
        value = readings.get(sensor_id)
        if value is None:
            error = 'configured sensor identifier was not present in the lm-sensors snapshot'
    except Exception as exc:
        error = f'{type(exc).__name__}: {exc}'

    status = {
        'temperature': {
            'sensor': sensor_id,
            'available': value is not None,
            'error': error,
        }
    }
    return round(value, 2) if value is not None else None, status


def collect_dynamic(settings):
    data = _read_meminfo()
    total = data['MemTotal']
    available = data['MemAvailable']
    swap_total = data.get('SwapTotal', 0)
    swap_free = data.get('SwapFree', 0)
    swap_used = max(0, swap_total - swap_free)

    ram_used = max(0, total - available)
    result = {
        'memory.ram.used_mib': metric(_mib(ram_used), 'MiB'),
        'memory.ram.available_mib': metric(_mib(available), 'MiB'),
        'memory.ram.utilization_pct': metric(_pct(ram_used, total), '%'),
        'memory.ram.free_mib': metric(_mib(data.get('MemFree', 0)), 'MiB'),
        'memory.ram.cached_mib': metric(_mib(data.get('Cached', 0)), 'MiB'),
        'memory.ram.buffers_mib': metric(_mib(data.get('Buffers', 0)), 'MiB'),
        'memory.ram.shared_mib': metric(_mib(data.get('Shmem', 0)), 'MiB'),
        'memory.ram.slab_mib': metric(_mib(data.get('Slab', 0)), 'MiB'),
        'memory.ram.slab_reclaimable_mib': metric(_mib(data.get('SReclaimable', 0)), 'MiB'),
        'memory.ram.slab_unreclaimable_mib': metric(_mib(data.get('SUnreclaim', 0)), 'MiB'),
        'memory.ram.active_mib': metric(_mib(data.get('Active', 0)), 'MiB'),
        'memory.ram.inactive_mib': metric(_mib(data.get('Inactive', 0)), 'MiB'),
        'memory.ram.dirty_mib': metric(_mib(data.get('Dirty', 0)), 'MiB'),
        'memory.ram.writeback_mib': metric(_mib(data.get('Writeback', 0)), 'MiB'),
        'memory.swap.total_mib': metric(_mib(swap_total), 'MiB'),
        'memory.swap.used_mib': metric(_mib(swap_used), 'MiB'),
        'memory.swap.free_mib': metric(_mib(swap_free), 'MiB'),
        'memory.swap.utilization_pct': metric(_pct(swap_used, swap_total), '%'),
    }

    configured_sensors = settings.get('memory_sensors', {})
    if configured_sensors:
        temperature, sensor_status = _collect_configured_temperature_sensor(
            configured_sensors, settings.get('timeout_ms', 500)
        )
        result['memory.ram.temperature_c'] = metric(temperature, '°C')
        result['memory.sensor_status'] = metric(sensor_status, 'json')

    try:
        pressure = _read_pressure()
    except OSError:
        pressure = {}
    for pressure_type in ('some', 'full'):
        if pressure_type not in pressure:
            continue
        values = pressure[pressure_type]
        prefix = f'memory.pressure.{pressure_type}'
        result[f'{prefix}_avg10_pct'] = metric(values['avg10'], '%')
        result[f'{prefix}_avg60_pct'] = metric(values['avg60'], '%')
        result[f'{prefix}_avg300_pct'] = metric(values['avg300'], '%')
        result[f'{prefix}_total_us'] = metric(values['total'], 'us')

    for device_name, values in _collect_zram().items():
        prefix = f'memory.zram.{device_name}'
        original = values['original']
        compressed = values['compressed']
        memory_used = values['memory_used']
        result[f'{prefix}.disksize_mib'] = metric(_mib(values['disksize']), 'MiB')
        result[f'{prefix}.memory_limit_mib'] = metric(_mib(values['memory_limit']), 'MiB')
        result[f'{prefix}.original_mib'] = metric(_mib(original), 'MiB')
        result[f'{prefix}.compressed_mib'] = metric(_mib(compressed), 'MiB')
        result[f'{prefix}.memory_used_mib'] = metric(_mib(memory_used), 'MiB')
        result[f'{prefix}.compression_ratio'] = metric(
            round(original / compressed, 2) if compressed else None, 'ratio'
        )
        result[f'{prefix}.memory_efficiency_pct'] = metric(
            _pct(original, memory_used), '%'
        )

    return result


def collect_static(settings):
    del settings
    data = _read_meminfo()
    return {'memory.ram.total_mib': metric(_mib(data['MemTotal']), 'MiB')}
