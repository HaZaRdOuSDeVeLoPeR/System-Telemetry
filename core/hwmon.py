from __future__ import annotations
import os
import threading
import time
from pathlib import Path


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None


class _OpenTextFile:
    __slots__ = ("fd", "lock")

    def __init__(self, fd: int):
        self.fd = fd
        self.lock = threading.Lock()


class PersistentTextReader:
    """Reuse read-only descriptors for frequently sampled procfs/sysfs text files.

    Each read seeks back to offset zero before reading. Per-path locks protect the
    shared file offset when multiple collector jobs read the same attribute.
    Failed descriptors are discarded and reopened once. Call close() during
    collector shutdown.
    """

    MAX_BYTES = 1024 * 1024

    def __init__(self):
        self._entries: dict[Path, _OpenTextFile] = {}
        self._lock = threading.RLock()

    def _get_entry(self, path: Path) -> _OpenTextFile | None:
        with self._lock:
            entry = self._entries.get(path)
            if entry is not None:
                return entry
            try:
                fd = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
            except OSError:
                return None
            entry = _OpenTextFile(fd)
            self._entries[path] = entry
            return entry

    def _discard(self, path: Path, entry: _OpenTextFile) -> None:
        with self._lock:
            if self._entries.get(path) is entry:
                self._entries.pop(path, None)
            try:
                os.close(entry.fd)
            except OSError:
                pass

    def read_text(self, path: Path, encoding: str = "utf-8") -> str | None:
        path = Path(path)
        for attempt in range(2):
            entry = self._get_entry(path)
            if entry is None:
                return None
            try:
                with entry.lock:
                    os.lseek(entry.fd, 0, os.SEEK_SET)
                    chunks: list[bytes] = []
                    total = 0
                    while True:
                        chunk = os.read(entry.fd, min(65536, self.MAX_BYTES + 1 - total))
                        if not chunk:
                            break
                        chunks.append(chunk)
                        total += len(chunk)
                        if total > self.MAX_BYTES:
                            raise OSError("procfs/sysfs text attribute exceeded reader limit")
                return b"".join(chunks).decode(encoding).strip()
            except (OSError, UnicodeError):
                self._discard(path, entry)
                if attempt:
                    return None
        return None

    def invalidate(self, path: Path) -> None:
        path = Path(path)
        with self._lock:
            entry = self._entries.pop(path, None)
        if entry is not None:
            with entry.lock:
                try:
                    os.close(entry.fd)
                except OSError:
                    pass

    def close(self) -> None:
        with self._lock:
            entries = list(self._entries.items())
            self._entries.clear()
        for _path, entry in entries:
            with entry.lock:
                try:
                    os.close(entry.fd)
                except OSError:
                    pass


class HwmonReader:
    def __init__(self, sys_root: Path):
        self.sys_root = sys_root
        self.file_reader = PersistentTextReader()
        self.lock = threading.Lock()
        self.hwmon_chips: dict[str, Path | None] = {}
        self.hwmon_inputs: dict[tuple[str, str], Path | None] = {}
        self.hwmon_retry_at: dict[tuple[str, str], float] = {}

    def read_text(self, path: Path, encoding: str = "utf-8") -> str | None:
        return self.file_reader.read_text(path, encoding)

    def close(self) -> None:
        self.file_reader.close()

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
            if path is not None:
                self.file_reader.invalidate(path)
            # Handles hwmon re-enumeration without scanning on every normal read.
            with self.lock:
                self.hwmon_chips.pop(chip_name, None)
                self.hwmon_inputs.pop((chip_name, label), None)
                self.hwmon_retry_at.pop((chip_name, label), None)
                self.hwmon_retry_at.pop((chip_name, "__chip__"), None)
            path = self.discover_input(chip_name, label)
        raw = self.read_text(path) if path else None
        if raw is None:
            return None
        try:
            value = float(raw)
        except ValueError:
            return None
        return value / 1000.0 if path and path.name.startswith("temp") else value
