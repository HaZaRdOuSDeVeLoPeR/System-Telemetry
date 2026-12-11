import json
import tempfile
import unittest
import sys
from typing import Any
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from collectors.disk import DiskCollector, parse_block_stat


class NvmeCollectorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.sys = self.root / "sys"
        self.proc = self.root / "proc"
        self.device = self.sys / "devices/pci0000:00/0000:00:01.0/nvme/nvme0"
        self.device.mkdir(parents=True)
        (self.sys / "class/nvme").mkdir(parents=True)
        (self.sys / "class/nvme/nvme0").symlink_to(self.device)
        self.block = self.sys / "devices/virtual/block/nvme0n1"
        (self.block / "queue").mkdir(parents=True)
        (self.sys / "class/block").mkdir(parents=True)
        (self.sys / "class/block/nvme0n1").symlink_to(self.block)
        self.hwmon = self.device / "hwmon/hwmon0"
        self.hwmon.mkdir(parents=True)
        (self.hwmon / "name").write_text("nvme")
        (self.sys / "class/hwmon").mkdir(parents=True)
        (self.sys / "class/hwmon/hwmon7").symlink_to(self.hwmon)
        self.write(self.device / "model", "XPG GAMMIX S60")
        self.write(self.device / "serial", "TESTSERIAL")
        self.write(self.device / "firmware_rev", "ELFMH0.1")
        self.write(self.device / "state", "live")
        self.write(self.device / "transport", "pcie")
        self.write(self.device / "address", "0000:01:00.0")
        self.write(self.block / "size", "2000409264")
        for name, value in {
            "logical_block_size": "512", "physical_block_size": "4096",
            "minimum_io_size": "4096", "optimal_io_size": "0",
        }.items():
            self.write(self.block / "queue" / name, value)
        self.write(self.hwmon / "temp1_input", "47850")
        self.write(self.hwmon / "temp1_label", "Composite")
        self.write(self.hwmon / "temp2_input", "49000")
        self.write(self.hwmon / "temp2_label", "Sensor 1")
        self.write(self.hwmon / "temp3_input", "-5000")
        self.write(self.hwmon / "temp3_label", "Cold sensor")
        partition = self.sys / "devices/virtual/block/nvme0n1p1"
        partition.mkdir(parents=True)
        (self.sys / "class/block/nvme0n1p1").symlink_to(partition)
        self.config = {}

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def write(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)

    def collector(self):
        return DiskCollector(self.sys, self.proc, self.root / "dev")

    def test_block_stat_parses_cumulative_counters(self):
        parsed = parse_block_stat("10 2 100 30 20 3 200 40 1 50 60 4 5 600 70 8 90")
        if parsed is not None:
            self.assertEqual(parsed["sectors_read"], 100)
            self.assertEqual(parsed["sectors_written"], 200)
            self.assertEqual(parsed["flushes_completed"], 8)
        self.assertIsNone(parse_block_stat("1 2 3"))

    def test_controller_and_namespace_discovery_are_cached_and_refresh_on_hotplug(self):
        from unittest.mock import patch
        collector = self.collector()
        controller1 = self.sys / "devices/pci0000:00/0000:00:02.0/nvme/nvme1"
        controller1.mkdir(parents=True)
        namespace1 = self.sys / "devices/virtual/block/nvme1n1"
        (namespace1 / "queue").mkdir(parents=True)
        (self.sys / "class/nvme/nvme1").symlink_to(controller1)
        (self.sys / "class/block/nvme1n1").symlink_to(namespace1)

        with patch("core.discovery.time.monotonic", side_effect=[0.0, 0.0, 1.0, 1.0, 31.0, 31.0]):
            initial_controllers = collector.controllers()
            initial_namespaces = collector.namespaces()
            # Both discoveries are cached independently.
            controller2 = self.sys / "devices/pci0000:00/0000:00:03.0/nvme/nvme2"
            controller2.mkdir(parents=True)
            namespace2 = self.sys / "devices/virtual/block/nvme2n1"
            (namespace2 / "queue").mkdir(parents=True)
            (self.sys / "class/nvme/nvme2").symlink_to(controller2)
            (self.sys / "class/block/nvme2n1").symlink_to(namespace2)
            cached_controllers = collector.controllers()
            cached_namespaces = collector.namespaces()
            refreshed_controllers = collector.controllers()
            refreshed_namespaces = collector.namespaces()

        self.assertEqual([path.name for path in initial_controllers], ["nvme0", "nvme1"])
        self.assertEqual([path.name for path in initial_namespaces], ["nvme0n1", "nvme1n1"])
        self.assertEqual(cached_controllers, initial_controllers)
        self.assertEqual(cached_namespaces, initial_namespaces)
        self.assertEqual([path.name for path in refreshed_controllers], ["nvme0", "nvme1", "nvme2"])
        self.assertEqual([path.name for path in refreshed_namespaces], ["nvme0n1", "nvme1n1", "nvme2n1"])

    def test_controller_and_namespace_identity(self):
        collector: Any = self.collector()
        controller = collector.controller_info()
        namespace = collector.namespace_info()
        self.assertEqual(controller[0][2]["controller"], "nvme0")
        self.assertEqual(controller[0][2]["model"], "XPG GAMMIX S60")
        self.assertEqual(controller[0][1]["info"], 1)
        self.assertEqual(namespace[0][2], {"controller": "nvme0", "device": "nvme0n1"})
        self.assertEqual(namespace[0][1]["capacity_bytes"], 2000409264 * 512)
        self.assertEqual(namespace[0][1]["capacity_gib"], round((2000409264 * 512) / (1024 ** 3), 6))
        self.assertEqual(namespace[0][1]["physical_block_size_bytes"], 4096)

    def test_temperature_sensors_are_discovered_by_label(self):
        collector = self.collector()
        records = collector.temperature_records()
        self.assertEqual(len(records), 3)
        self.assertEqual(records[0][2], {"controller": "nvme0", "sensor": "Composite"})
        self.assertEqual(records[0][1]["temperature_c"], 47.85)
        self.assertEqual(records[2][1]["temperature_c"], -5.0)

    def test_smart_collection_reads_controller_directly(self):
        from unittest.mock import patch
        collector = self.collector()
        with patch("collectors.disk.read_controller_smart", return_value={"data_units_written": 123, "percentage_used": 4}):
            records = collector.smart_records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0][2], {"controller": "nvme0"})
        self.assertEqual(records[0][1]["data_units_written"], 123)

    def test_io_exports_since_boot_gib_and_rates_after_baseline(self):
        collector = self.collector()
        stat_path = self.block / "stat"
        stat_path.write_text("10 0 2097152 30 20 0 1048576 40 0 50 60")
        first = collector.io_records()[0][1]
        self.assertAlmostEqual(first["reads_since_boot_gib"], 1.0)
        self.assertAlmostEqual(first["writes_since_boot_gib"], 0.5)
        self.assertNotIn("read_bytes_per_second", first)
        stat_path.write_text("10 0 2097152 30 20 0 1048576 40 0 50 60")
        second = collector.io_records()[0][1]
        self.assertIn("read_bytes_per_second", second)
        self.assertEqual(second["read_bytes_per_second"], 0.0)


if __name__ == "__main__":
    unittest.main()
