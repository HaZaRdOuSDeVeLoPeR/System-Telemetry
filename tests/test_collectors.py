import tempfile
import unittest
from pathlib import Path

import collectors
from core.registry import get_collector, registered_collectors


class CollectorTests(unittest.TestCase):
    def test_only_one_registered_entrypoint_per_device(self):
        self.assertEqual(set(registered_collectors()), {
            "cpu.collect_metric", "memory.collect_metric", "disk.collect_metric", "gpu.collect_metric",
            "graphics.collect_metric", "development.collect_metric",
        })

    def test_cpu_identity_from_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = root / "proc"
            proc.mkdir()
            (proc / "cpuinfo").write_text("vendor_id : AuthenticAMD\nmodel name : AMD Ryzen 5 7600X\n")
            result = get_collector("cpu.collect_metric")({
                "sys_root": str(root / "sys"), "proc_root": str(proc),
                "metric": {"name": "cpu_identity", "source": "procfs", "fields": ["vendor_id", "model_name"]},
            })
            self.assertEqual(result["cpu.vendor"].value, "AuthenticAMD")
            self.assertEqual(result["cpu.model"].value, "AMD Ryzen 5 7600X")

    def test_memory_usage_from_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = root / "proc"
            proc.mkdir()
            (proc / "meminfo").write_text("MemTotal: 16000000 kB\nMemFree: 8000000 kB\nMemAvailable: 1000000 kB\n")
            result = get_collector("memory.collect_metric")({
                "sys_root": str(root / "sys"), "proc_root": str(proc), "dev_root": str(root / "dev"),
                "metric": {"name": "memory_usage", "fields": {"total_bytes": "MemTotal", "available_bytes": "MemAvailable"}},
            })
            self.assertEqual(result["memory.ram.total_bytes"].value, 16000000 * 1024)
            self.assertEqual(result["memory.ram.usage_bytes"].value, 15000000 * 1024)
            self.assertEqual(result["memory.ram.usage_bytes"].unit, "B")

    def test_disk_inventory_empty_sysfs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sys/class/nvme").mkdir(parents=True)
            (root / "sys/class/block").mkdir(parents=True)
            result = get_collector("disk.collect_metric")({
                "sys_root": str(root / "sys"), "proc_root": str(root / "proc"), "dev_root": str(root / "dev"),
                "metric": {"name": "nvme_controller_info", "source": "sysfs"},
            })
            self.assertEqual(result, {})


if __name__ == "__main__":
    unittest.main()
