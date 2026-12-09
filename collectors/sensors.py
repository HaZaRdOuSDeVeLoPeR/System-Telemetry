"""Collect all numeric readings exposed by lm-sensors."""
from __future__ import annotations

import json
import math

import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
	sys.path.insert(0, ROOT)

from helpers.common import metric, run_command

def read_sensor_snapshot(settings):
    """Return the raw lm-sensors JSON snapshot."""
    raw = run_command(["sensors", "-j"], settings["timeout_ms"])
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("lm-sensors JSON root must be an object")
    return data


def flatten_readings(data):
    """Flatten numeric hwmon input fields while preserving full sensor IDs."""
    readings = {}
    for chip, values in data.items():
        if not isinstance(values, dict):
            continue
        for label, fields in values.items():
            if not isinstance(fields, dict):
                continue
            for field, value in fields.items():
                if (field.endswith("_input") and isinstance(value, (int, float))
                        and not isinstance(value, bool) and math.isfinite(value)):
                    readings[f"{chip}.{label}.{field}"] = value
    return readings


def collect_readings(settings):
    data = read_sensor_snapshot(settings)
    return {"sensors.readings": metric(flatten_readings(data), "json")}
