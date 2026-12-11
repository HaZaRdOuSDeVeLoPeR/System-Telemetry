from __future__ import annotations

import math
import re
from typing import Any

from .models import Metric


def _slug(value: Any) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", str(value)).strip("_").lower() or "unknown"


def _unit(field: str, value: Any) -> str:
    name = field.lower()
    if name.endswith(("_bytes", "_bytes_total")): return "B"
    if name.endswith("_bytes_per_second"): return "B/s"
    if name.endswith("_seconds"): return "s"
    if name.endswith("_minutes"): return "min"
    if name.endswith("_ns"): return "ns"
    if name.endswith(("_gib", "_tib")): return "GiB" if name.endswith("_gib") else "TiB"
    if name.endswith("_mhz"): return "MHz"
    if name.endswith("_mts"): return "MT/s"
    if name.endswith("_gb_per_s"): return "GB/s"
    if name.endswith(("_average_w", "_w")): return "W"
    if name.endswith(("_temperature_c", "_c")): return "°C"
    if name.endswith(("_voltage_v", "_v")): return "V"
    if name.endswith(("_pct", "_percent")) or name.startswith("usage_") or name.startswith("avg"): return "%"
    if name.endswith("_kelvin"): return "K"
    if name.endswith("_us"): return "us"
    if name.endswith("_ms"): return "ms"
    if name.endswith("_j"): return "J"
    if isinstance(value, bool): return "bool"
    if isinstance(value, str): return "text"
    if isinstance(value, (dict, list)): return "json"
    return "count"


def _metric(result: dict[str, Metric], name: str, value: Any, source: str) -> None:
    if isinstance(value, float) and not math.isfinite(value):
        return
    result[name] = Metric(value, _unit(name.rsplit(".", 1)[-1], value), source)
