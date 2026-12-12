import json
import unittest
from pathlib import Path


class SourceCatalogueTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[1] / "config/devices"

    def test_job_intervals_match_the_original_metric_catalogue(self):
        expected = {
            "cpu": {
                "identity": 3600000, "topology": 3600000, "cache": 3600000,
                "frequency_limits": 600000, "frequency": 1500, "usage": 1000,
                "temperature": 2000, "voltage": 2000, "sensor_status": 300000,
                "energy": 1500,
            },
            "memory": {
                "usage": 2000, "swap": 2000, "vmstat": 4000, "pressure": 4000,
                "static": 3600000, "dimm_temperature": 4000, "voltage": 3000,
                "bandwidth": 2000, "controller": 3600000, "voltage_clock": 3000,
            },
            "disk": {
                "controller_info": 3600000, "namespace_info": 3600000,
                "temperature": 2000, "io": 1500, "smart": 600000,
            },
            "gpu": {
                "identity": 3600000, "telemetry": 1000, "memory_fan": 3000,
                "sensors": 2000, "pcie_throughput": 5000,
            },
            "graphics": {"inventory": 3600000},
            "development": {"inventory": 3600000},
        }
        for device, intervals in expected.items():
            config = json.loads((self.root / f"{device}.json").read_text())
            actual = {job["name"]: job["interval_ms"] for job in config["jobs"]}
            self.assertEqual(actual, intervals)

    def test_cpu_fields_and_sensor_catalogue_match_original_scope(self):
        config = json.loads((self.root / "cpu.json").read_text())
        metrics = {job["settings"]["metric"]["name"]: job["settings"]["metric"] for job in config["jobs"]}
        self.assertEqual(metrics["cpu_usage"]["fields"], ["usage_user", "usage_system", "usage_total"])
        self.assertEqual(metrics["cpu_temperature"]["sensors"], [
            {"chip": "k10temp", "label": "Tctl", "field": "package_c", "unit": "Cel"},
            {"chip": "k10temp", "label": "Tccd1", "field": "ccd1_c", "unit": "Cel"},
        ])
        self.assertEqual(metrics["cpu_sensor_status"]["chips"], ["k10temp", "nct6687"])
        memory = json.loads((self.root / "memory.json").read_text())
        jobs = {job["name"]: job for job in memory["jobs"]}
        self.assertEqual(jobs["controller"]["settings"]["metric"]["source"], "ryzen_smu")
        self.assertEqual(jobs["controller"]["interval_ms"], 3600000)
        self.assertEqual(jobs["voltage_clock"]["settings"]["metric"]["name"], "memory_controller_clocks")
        self.assertEqual(jobs["voltage_clock"]["settings"]["metric"]["fields"], [
            "vddcr_soc_v", "vddcr_misc_v", "fclk_mhz", "uclk_mhz", "mclk_mhz", "cldo_vddp_v",
        ])
        self.assertEqual(jobs["voltage_clock"]["interval_ms"], 3000)

    def test_graphics_runs_in_a_subprocess_and_development_runs_in_a_thread(self):
        graphics = json.loads((self.root / "graphics.json").read_text())
        development = json.loads((self.root / "development.json").read_text())
        self.assertEqual(graphics["jobs"][0]["execution"], "process")
        self.assertEqual(graphics["jobs"][0]["timeout_ms"], 20000)
        self.assertEqual(development["jobs"][0]["execution"], "thread")
        self.assertEqual(development["jobs"][0]["timeout_ms"], 60000)

    def test_gpu_jobs_keep_expensive_pcie_sampling_separate(self):
        gpu = json.loads((self.root / "gpu.json").read_text())
        jobs = {job["name"]: job for job in gpu["jobs"]}
        self.assertEqual(jobs["telemetry"]["settings"]["metric"]["name"], "gpu_telemetry")
        self.assertEqual(jobs["memory_fan"]["settings"]["metric"]["name"], "gpu_memory_fan")
        self.assertEqual(jobs["sensors"]["settings"]["metric"]["name"], "gpu_sensors")
        self.assertEqual(jobs["pcie_throughput"]["interval_ms"], 5000)
        self.assertEqual(jobs["pcie_throughput"]["timeout_ms"], 3000)


if __name__ == "__main__":
    unittest.main()
