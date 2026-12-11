import json
import unittest
from pathlib import Path


class SourceCatalogueTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[1] / "config/devices"

    def test_job_intervals_match_the_original_metric_catalogue(self):
        expected = {
            "cpu": {
                "identity": 600000, "topology": 600000, "cache": 600000,
                "frequency_limits": 600000, "frequency": 500, "usage": 1000,
                "temperature": 1000, "voltage": 2000, "sensor_status": 10000,
                "energy": 1000,
            },
            "memory": {
                "usage": 1000, "swap": 2000, "vmstat": 1000, "pressure": 1000,
                "static": 600000, "dimm_temperature": 2000, "voltage": 2000,
                "bandwidth": 1000, "controller": 5000,
            },
            "disk": {
                "controller_info": 600000, "namespace_info": 600000,
                "temperature": 2000, "io": 1000, "smart": 5000,
            },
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


if __name__ == "__main__":
    unittest.main()
