import json,time,re,math
from pathlib import Path
from .common import metric,run_command

def _find_cpu_temperature(data, preferred_chip='auto', preferred_label='auto'):
    if preferred_chip not in (None, '', 'auto'):
        labels = [preferred_label] if preferred_label not in (None, '', 'auto') else []
        labels += [key for key in data.get(preferred_chip, {}) if key not in labels]
        for label in labels:
            fields = data.get(preferred_chip, {}).get(label, {})
            value = fields.get('temp1_input') if isinstance(fields, dict) else None
            if isinstance(value, (int, float)) and math.isfinite(value):
                return float(value), preferred_chip, label
        raise RuntimeError(f'CPU sensor {preferred_chip}/{preferred_label} unavailable')

    chip_priority = ('k10temp', 'coretemp', 'zenpower', 'cpu')
    label_priority = tuple(x.lower() for x in ([preferred_label] if preferred_label not in (None, '', 'auto') else [])) + ('tctl', 'tdie', 'package id 0', 'cpu', 'core 0')
    candidates = []
    for chip, labels in data.items():
        if not isinstance(labels, dict):
            continue
        chip_lower = chip.lower()
        chip_rank = next((i for i, token in enumerate(chip_priority) if token in chip_lower), len(chip_priority))
        for label, fields in labels.items():
            if not isinstance(fields, dict):
                continue
            value = fields.get('temp1_input')
            if not isinstance(value, (int, float)) or not math.isfinite(value):
                continue
            label_lower = label.lower()
            label_rank = next((i for i, token in enumerate(label_priority) if token in label_lower), len(label_priority))
            candidates.append((chip_rank, label_rank, chip, label, float(value)))
    if not candidates:
        raise RuntimeError('no recognizable CPU temperature sensor found; configure cpu_sensor_chip and cpu_sensor_label')
    _, _, chip, label, value = min(candidates)
    return value, chip, label


def collect_temperature(s):
    data = json.loads(run_command(['sensors', '-j'], s['timeout_ms']))
    value, _, _ = _find_cpu_temperature(
        data, s.get('cpu_sensor_chip', 'auto'), s.get('cpu_sensor_label', 'auto')
    )
    return {'cpu.temperature_c': metric(round(value, 1), '°C')}

def _counters():
    f=Path('/proc/stat').read_text().splitlines()[0].split()
    if not f or f[0]!='cpu': raise RuntimeError('aggregate CPU counters unavailable')
    v=[int(x) for x in f[1:]]; return sum(v[:8]),v[3]+(v[4] if len(v)>4 else 0)

def collect_utilization(s):
    a=_counters(); time.sleep(max(25,min(int(s.get('cpu_utilization_sample_ms',150)),1000))/1000); b=_counters(); total=b[0]-a[0]; idle=b[1]-a[1]
    v=round(100*(1-idle/total),1) if total>0 else 0.0
    return {'cpu.utilization_pct':metric(max(0.0,min(100.0,v)),'%')}


def _cache_size_bytes(text):
    """Convert Linux sysfs cache size strings (for example 32K or 1M) to bytes."""
    value = text.strip().upper()
    match = re.fullmatch(r"(\d+)([KMG]?)", value)
    if not match:
        raise ValueError(f"unsupported cache size: {text!r}")
    amount = int(match.group(1))
    multiplier = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3}[match.group(2)]
    return amount * multiplier


def collect_cache_sizes(s):
    """Collect aggregate L1/L2/L3 cache capacities, counting shared caches once."""
    root = Path("/sys/devices/system/cpu")
    totals = {1: 0, 2: 0, 3: 0}
    seen = set()

    for index in root.glob("cpu[0-9]*/cache/index*"):
        try:
            level = int((index / "level").read_text().strip())
            if level not in totals:
                continue
            cache_type = (index / "type").read_text().strip().lower()
            shared = (index / "shared_cpu_list").read_text().strip()
            size = _cache_size_bytes((index / "size").read_text())
        except (OSError, ValueError):
            continue

        # Each logical CPU exposes the same shared cache in sysfs. Count each
        # physical cache instance once, while keeping Data/Instruction caches
        # distinct at L1.
        identity = (level, cache_type, shared)
        if identity in seen:
            continue
        seen.add(identity)
        totals[level] += size

    if not seen:
        raise RuntimeError("CPU cache topology unavailable under /sys/devices/system/cpu")

    return {
        "cpu.cache_l1_bytes": metric(totals[1], "bytes"),
        "cpu.cache_l2_bytes": metric(totals[2], "bytes"),
        "cpu.cache_l3_bytes": metric(totals[3], "bytes"),
    }
