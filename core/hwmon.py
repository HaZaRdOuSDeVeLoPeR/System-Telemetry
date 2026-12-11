from __future__ import annotations
import threading
import time
from pathlib import Path


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None


class HwmonReader:
    def __init__(self, sys_root: Path):
        self.sys_root = sys_root
        self.lock = threading.Lock()
        self.hwmon_chips: dict[str, Path | None] = {}
        self.hwmon_inputs: dict[tuple[str, str], Path | None] = {}
        self.hwmon_retry_at: dict[tuple[str, str], float] = {}

    def discover_chip(self, chip_name: str, refresh: bool = False) -> Path | None:
        with self.lock:
            if not refresh and chip_name in self.hwmon_chips:
                cached = self.hwmon_chips[chip_name]
                retry_key = (chip_name, "__chip__")
                if cached is not None and cached.exists():
                    return cached
                if cached is None and time.monotonic() < self.hwmon_retry_at.get(retry_key, 0.0):
                    return None
            found = None
            for candidate in (self.sys_root / "class/hwmon").glob("hwmon*"):
                if read_text(candidate / "name") == chip_name:
                    found = candidate
                    break
            self.hwmon_chips[chip_name] = found
            self.hwmon_retry_at[(chip_name, "__chip__")] = time.monotonic() + 30.0
            return found

    def discover_input(self, chip_name: str, label: str) -> Path | None:
        key = (chip_name, label)
        with self.lock:
            if key in self.hwmon_inputs:
                cached = self.hwmon_inputs[key]
                if cached is not None and cached.exists():
                    return cached
                if cached is None and time.monotonic() < self.hwmon_retry_at.get(key, 0.0):
                    return None
        chip = self.discover_chip(chip_name)
        found = None
        if chip is not None:
            for label_path in chip.glob("*_label"):
                if read_text(label_path) == label:
                    found = label_path.with_name(label_path.name.removesuffix("_label") + "_input")
                    break
        with self.lock:
            self.hwmon_inputs[key] = found
            self.hwmon_retry_at[key] = time.monotonic() + 30.0
        return found

    def hwmon_value(self, chip_name: str, label: str) -> float | None:
        path = self.discover_input(chip_name, label)
        if path is None or not path.exists():
            # Handles hwmon re-enumeration without scanning on every normal read.
            with self.lock:
                self.hwmon_chips.pop(chip_name, None)
                self.hwmon_inputs.pop((chip_name, label), None)
                self.hwmon_retry_at.pop((chip_name, label), None)
                self.hwmon_retry_at.pop((chip_name, "__chip__"), None)
            path = self.discover_input(chip_name, label)
        raw = read_text(path) if path else None
        if raw is None:
            return None
        try:
            value = float(raw)
        except ValueError:
            return None
        return value / 1000.0 if path and path.name.startswith("temp") else value
