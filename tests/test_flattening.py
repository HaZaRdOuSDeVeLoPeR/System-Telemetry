import unittest

from core.models import Metric
from collectors.cpu import _flatten_cpu
from collectors.memory import _flatten_memory
from collectors.disk import _flatten_disk
from pathlib import Path
import json


class MetricFlatteningTests(unittest.TestCase):
    def test_cpu_identity_and_usage_are_flattened_into_device_namespace(self):
        values = _flatten_cpu([
            ("cpu_identity", {"info": 1}, {"vendor_id": "AuthenticAMD", "model_name": "Ryzen", "cpu_family": "25"}),
            ("cpu", {"usage_total": 12.5, "usage_user": 8.0}, {"cpu": "cpu-total"}),
            ("cpu", {"usage_total": 20.0}, {"cpu": "0"}),
        ])
        self.assertEqual(values["cpu.vendor"].value, "AuthenticAMD")
        self.assertEqual(values["cpu.model"].value, "Ryzen")
        self.assertEqual(values["cpu.utilization_pct"].value, 12.5)
        self.assertEqual(values["cpu.cpu0.usage_total_pct"].value, 20.0)

    def test_byte_units_use_unambiguous_byte_symbol(self):
        from core.metrics import _unit
        self.assertEqual(_unit("total_bytes", 1024), "B")
        self.assertEqual(_unit("read_bytes_per_second", 1024), "B/s")

    def test_memory_spd_and_controller_dimensions_are_preserved(self):
        values = _flatten_memory([
            ("memory_dimm_info", {"ranks": 2, "crc_valid": True}, {"slot": "6-50", "dram_type": "DDR5", "part_number": "MODULE"}),
            ("memory_controller", {"mclk_mhz": 2000.0, "tcl": 36}, {"channel": "0"}),
            ("memory_pressure", {"avg10": 0.1, "total_us": 123}, {"scope": "some"}),
        ])
        self.assertEqual(values["memory.dimm.6-50.part_number"].value, "MODULE")
        self.assertEqual(values["memory.controller.channel0.mclk_mhz"].value, 2000.0)
        self.assertEqual(values["memory.pressure.some.avg10"].unit, "%")

    def test_disk_smart_and_namespace_metrics_are_flattened(self):
        values = _flatten_disk([
            ("nvme_namespace_info", {"namespace_id": 1, "capacity_bytes": 1024}, {"controller": "nvme0", "device": "nvme0n1"}),
            ("nvme_smart", {"temperature_c": 48.0, "percentage_used": 3}, {"controller": "nvme0"}),
        ])
        self.assertEqual(values["disk.nvme0n1.capacity_bytes"].value, 1024)
        self.assertEqual(values["disk.nvme0.smart.temperature_c"].value, 48.0)

    def test_device_collectors_do_not_own_execution_pools(self):
        from collectors.cpu import CPUCollector
        from collectors.memory import MemoryCollector
        from collectors.disk import DiskCollector
        from pathlib import Path
        cpu = CPUCollector(Path("/sys"), Path("/proc"))
        memory = MemoryCollector(Path("/sys"), Path("/proc"))
        disk = DiskCollector(Path("/sys"), Path("/proc"), Path("/dev"))
        try:
            for collector in (cpu, memory, disk):
                self.assertFalse(hasattr(collector, "executor"))
                self.assertFalse(hasattr(collector, "deadlines"))
        finally:
            memory.close()

    def test_device_configs_cover_all_telegraf_metric_groups(self):
        root = Path(__file__).resolve().parents[1] / "config/devices"
        expected = {
            "cpu": {"cpu_identity", "cpu_topology", "cpu_cache", "cpu_frequency_limits", "cpu_frequency", "cpu_usage", "cpu_temperature", "cpu_voltage", "cpu_sensor_status", "cpu_energy"},
            "memory": {"memory_usage", "memory_swap", "memory_vmstat", "memory_pressure", "memory_static", "memory_dimm_temperature", "memory_voltage", "memory_bandwidth", "memory_controller", "memory_controller_clocks"},
            "disk": {"nvme_controller_info", "nvme_namespace_info", "nvme_temperature", "nvme_io", "nvme_smart"},
        }
        for device, names in expected.items():
            config = json.loads((root / f"{device}.json").read_text())
            actual = {job["settings"]["metric"]["name"] for job in config["jobs"]}
            self.assertEqual(actual, names)


if __name__ == "__main__":
    unittest.main()
