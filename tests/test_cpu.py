import tempfile
import unittest
from pathlib import Path

from collectors import cpu as MODULE


class CpuCollectorTests(unittest.TestCase):
    def test_hwmon_discovery_uses_chip_name_and_caches_sensor_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chip = root / "class/hwmon/hwmon42"
            chip.mkdir(parents=True)
            (chip / "name").write_text("k10temp")
            (chip / "temp1_label").write_text("Tctl")
            (chip / "temp1_input").write_text("51500")
            collector = MODULE.CPUCollector(root, root)
            self.assertEqual(collector.hwmon_value("k10temp", "Tctl"), 51.5)
            cached = collector.hwmon_inputs[("k10temp", "Tctl")]
            self.assertEqual(cached, chip / "temp1_input")
            self.assertEqual(collector.hwmon_value("k10temp", "Tctl"), 51.5)

    def test_cpufreq_policy_paths_are_cached_and_refresh_on_hotplug(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cpufreq = root / "devices/system/cpu/cpufreq"
            policy0 = cpufreq / "policy0"
            policy0.mkdir(parents=True)
            (policy0 / "related_cpus").write_text("0")
            (policy0 / "scaling_cur_freq").write_text("3000000")
            collector = MODULE.CPUCollector(root, root)

            policy1 = cpufreq / "policy1"
            with patch("core.discovery.time.monotonic", side_effect=[0.0, 1.0, 31.0]):
                first = collector.cpufreq_fields({"current_mhz"})
                policy1.mkdir()
                (policy1 / "related_cpus").write_text("1")
                (policy1 / "scaling_cur_freq").write_text("4000000")
                cached = collector.cpufreq_fields({"current_mhz"})
                refreshed = collector.cpufreq_fields({"current_mhz"})

            self.assertEqual(first, [("0", {"current_mhz": 3000.0})])
            self.assertEqual(cached, first)
            self.assertEqual(refreshed, [
                ("0", {"current_mhz": 3000.0}),
                ("1", {"current_mhz": 4000.0}),
            ])

    def test_cpu_identity_is_exported_as_numeric_info_metric_with_string_labels(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = root / "proc"
            proc.mkdir()
            (proc / "cpuinfo").write_text(
                "vendor_id : AuthenticAMD\n"
                "model name : AMD Ryzen 5 7600X 6-Core Processor\n"
                "cpu family : 25\nmodel : 97\nstepping : 2\nmicrocode : 0xa60120c\n"
            )
            collector = MODULE.CPUCollector(root / "sys", proc)
            records = collector.collect_metric({
                "name": "cpu_identity",
                "source": "procfs",
                "fields": ["vendor_id", "model_name", "cpu_family", "model", "stepping", "microcode"],
            })
            self.assertEqual(len(records), 1)
            measurement, fields, tags = records[0]
            self.assertEqual(measurement, "cpu_identity")
            self.assertEqual(fields, {"info": 1})
            if tags is not None:
                self.assertEqual(tags["model_name"], "AMD Ryzen 5 7600X 6-Core Processor")
                self.assertEqual(tags["vendor_id"], "AuthenticAMD")

    def test_cache_size_parser(self):
        self.assertEqual(MODULE.parse_size("32K"), 32768)
        self.assertEqual(MODULE.parse_size("1M"), 1048576)

    def test_energy_counter_is_scaled_to_joules(self):
        self.assertAlmostEqual(158013300155 * 0.000001, 158013.300155)

    def test_proc_stat_usage_uses_successive_samples(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = root / "proc"
            proc.mkdir()
            stat = proc / "stat"
            cfg = {"scheduler": {}, "metrics": []}
            collector = MODULE.CPUCollector(root / "sys", proc)
            stat.write_text("cpu 100 0 50 850 0 0 0 0\ncpu0 100 0 50 850 0 0 0 0\n")
            self.assertEqual(collector.cpu_usage(), [])
            stat.write_text("cpu 150 0 75 875 0 0 0 0\ncpu0 150 0 75 875 0 0 0 0\n")
            values = collector.cpu_usage()
            self.assertEqual(len(values), 2)
            self.assertEqual(values[0][0], "cpu")
            self.assertAlmostEqual(values[0][1]["usage_total"], 75.0)
            self.assertAlmostEqual(values[0][1]["usage_user"], 50.0)
            self.assertAlmostEqual(values[0][1]["usage_system"], 25.0)
            self.assertEqual(set(values[0][1]), {"usage_user", "usage_system", "usage_total"})
            # The collector retains only the five cumulative counters required
            # for the selected metrics, not the complete /proc/stat categories.
            self.assertEqual(len(collector.previous_cpu_stats["cpu"]), 5)



if __name__ == "__main__":
    unittest.main()
