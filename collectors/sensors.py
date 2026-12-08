"""Collect all numeric readings exposed by lm-sensors."""
from __future__ import annotations
import json
import math
from .common import metric, run_command

def collect_readings(settings):
    raw = run_command(["sensors", "-j"], settings["timeout_ms"])
    data = json.loads(raw)
    readings = {}
    for chip, values in data.items():
        if not isinstance(values, dict):
            continue
        for label, fields in values.items():
            if not isinstance(fields, dict):
                continue
            for field, value in fields.items():
                if field.endswith("_input") and isinstance(value, (int, float)) and math.isfinite(value):
                    readings[f"{chip}.{label}.{field}"] = value
    return {"sensors.readings": metric(readings, "json")}
