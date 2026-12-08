from __future__ import annotations
import conftest
import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
import telemetry
from collectors import cpu, gpu, network, nvme
from collectors.registry import FUNCTIONS, OUTPUTS

class CacheTests(unittest.TestCase):
    def test_atomic_write_is_compact_and_world_readable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "metrics.json"
            telemetry.atomic_write(path, {"metrics": {"a": 1}})
            raw = path.read_text()
            self.assertEqual(raw, '{"metrics":{"a":1}}')
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)
            self.assertEqual(json.loads(raw), {"metrics": {"a": 1}})

    def test_registry_is_consistent(self):
        self.assertEqual(set(FUNCTIONS), set(OUTPUTS))

    def test_collector_timing_separates_queue_wait_and_execution(self):
        with patch.object(telemetry, "run_collector", return_value={"sample": 1}), \
             patch.object(telemetry.time, "monotonic", side_effect=[10.0, 10.025]), \
             patch.object(telemetry.time, "time", side_effect=[100.0, 100.025]):
            result, start, end, queue_wait, execution = telemetry.run_collector_timed(
                "cpu.collect", {}, 9.9
            )
        self.assertEqual(result, {"sample": 1})
        self.assertEqual(start, 100.0)
        self.assertEqual(end, 100.025)
        self.assertAlmostEqual(queue_wait, 100.0, places=6)
        self.assertAlmostEqual(execution, 25.0, places=6)


class NetworkTests(unittest.TestCase):
    @patch.object(network, "_read_counters", return_value={"eth0": {"rx_bytes": 3000, "tx_bytes": 6000}})
    def test_rates_use_in_memory_previous_snapshot(self, _):
        settings = {"_previous_counters": {"eth0": {"rx_bytes": 1000, "tx_bytes": 2000}},
                    "_previous_timestamp_epoch": 10.0}
        with patch.object(network.time, "time", return_value=12.0):
            result = network.collect_counters(settings)["network.interface_counters"]["value"]
        self.assertEqual(result["eth0"]["rx_bytes_per_sec"], 1000.0)
        self.assertEqual(result["eth0"]["tx_bytes_per_sec"], 2000.0)


class CpuSensorTests(unittest.TestCase):
    def test_auto_sensor_prefers_cpu_package_temperature(self):
        data = {
            "acpitz-acpi-0": {"temp1": {"temp1_input": 30.0}},
            "coretemp-isa-0000": {"Package id 0": {"temp1_input": 55.5}},
        }
        value, chip, label = cpu._find_cpu_temperature(data)
        self.assertEqual((value, chip, label), (55.5, "coretemp-isa-0000", "Package id 0"))


class GpuTests(unittest.TestCase):
    def _session_patch(self):
        test_case = self

        class FakeSession:
            def __init__(self, settings):
                self.settings = settings

            def __enter__(self):
                return self

            def request(self, command, args=None):
                return test_case._mock_lact(command, args, self.settings)

            def __exit__(self, exc_type, exc, tb):
                return False

        return patch.object(gpu, "_LactSession", FakeSession)

    def _mock_lact(self, command, args, settings):
        if command == "list_devices":
            return [{"id": "10DE:2684-0000:01:00.0", "name": "GeForce RTX", "device_type": "dedicated"}]
        if command == "device_stats":
            self.assertEqual(args, {"id": "10DE:2684-0000:01:00.0"})
            return {
                "busy_percent": 42,
                "temps": {"edge": {"value": 51.5, "primary": True}, "hotspot": {"value": 63.0}},
                "clockspeed": {"gpu_clockspeed": 2520, "vram_clockspeed": 10501, "sensors": {"memory": 10501}},
                "voltage": {"gpu": 1025, "sensors": {"vdd": 1025}},
                "vram": {"used": 2 * 1024 * 1024, "total": 12 * 1024 * 1024},
                "power": {"current": 180.5, "cap_current": 250.0, "sensors": {"board": 180.5}},
                "fan": {"pwm_current": 128, "pwm_max": 255, "speed_current": 1400},
                "performance_level": "auto",
            }
        raise AssertionError(command)

    def test_lact_dynamic_metrics_and_sensor_mapping(self):
        with self._session_patch():
            result = gpu.collect_dynamic({"timeout_ms": 1000})
        self.assertEqual(result["gpu.temperature_c"]["value"], 51.5)
        self.assertEqual(result["gpu.utilization_pct"]["value"], 42)
        self.assertEqual(result["gpu.vram_used_mib"]["value"], 2)
        self.assertEqual(result["gpu.core_clock_mhz"]["value"], 2520)
        self.assertEqual(result["gpu.fan_speed_pct"]["value"], 50.2)
        self.assertEqual(result["gpu.fan_speed_rpm"]["value"], 1400)
        self.assertEqual(result["gpu.voltage_mv"]["value"], 1025)
        self.assertIn("hotspot", result["gpu.sensors"]["value"]["10DE:2684-0000:01:00.0"])
        self.assertIsNone(result["gpu.encoder_utilization_pct"]["value"])

    def test_lact_static_metrics(self):
        with self._session_patch():
            result = gpu.collect_static({"timeout_ms": 1000})
        self.assertEqual(result["gpu.vram_total_mib"]["value"], 12)
        self.assertEqual(result["gpu.power_limit_w"]["value"], 250.0)

    def test_lact_api_error_is_reported(self):
        class BrokenSession:
            def __init__(self, settings):
                pass

            def __enter__(self):
                return self

            def request(self, command, args=None):
                raise RuntimeError("socket unavailable")

            def __exit__(self, exc_type, exc, tb):
                return False

        with patch.object(gpu, "_LactSession", BrokenSession):
            with self.assertRaisesRegex(RuntimeError, "socket unavailable"):
                gpu.collect_dynamic({"timeout_ms": 1000})

    def test_lact_unix_socket_protocol(self):
        with tempfile.TemporaryDirectory() as directory:
            socket_path = str(Path(directory) / "lactd.sock")
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(socket_path)
            server.listen(1)
            received = {}

            def serve():
                connection, _ = server.accept()
                with connection:
                    line = connection.makefile("rb").readline()
                    received.update(json.loads(line))
                    connection.sendall(b'{"status":"ok","data":[]}\n')
                server.close()

            thread = threading.Thread(target=serve)
            thread.start()
            result = gpu._lact_request("list_devices", None,
                                       {"lact_socket": socket_path, "timeout_ms": 1000})
            thread.join(timeout=2)
            self.assertEqual(result, [])
            self.assertEqual(received, {"command": "list_devices"})


    def test_lact_session_reuses_one_socket_for_multiple_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            socket_path = str(Path(directory) / "lactd.sock")
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(socket_path)
            server.listen(1)
            received = []
            errors = []

            def serve():
                try:
                    connection, _ = server.accept()
                    with connection:
                        stream = connection.makefile("rb")
                        for response in (b'{"status":"ok","data":[]}\n',
                                         b'{"status":"ok","data":{"busy_percent":1}}\n'):
                            line = stream.readline()
                            received.append(json.loads(line))
                            connection.sendall(response)
                        stream.close()
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    server.close()

            thread = threading.Thread(target=serve)
            thread.start()
            settings = {"lact_socket": socket_path, "timeout_ms": 1000}
            with gpu._LactSession(settings) as session:
                self.assertEqual(session.request("list_devices"), [])
                self.assertEqual(
                    session.request("device_stats", {"id": "gpu0"}),
                    {"busy_percent": 1}
                )
            thread.join(timeout=2)

            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(received, [
                {"command": "list_devices"},
                {"command": "device_stats", "args": {"id": "gpu0"}},
            ])


class NvmeTests(unittest.TestCase):
    @patch.object(nvme, "_controllers", return_value=["/dev/nvme0"])
    @patch.object(nvme, "run_command", return_value=json.dumps({"temperature": 319}))
    @patch.object(nvme.Path, "glob", return_value=[])
    def test_nvme_temperature_falls_back_to_smart_log_kelvin(self, _glob, _run, _controllers):
        result = nvme.collect_temperature({"nvme_sysfs_name": "nvme0", "timeout_ms": 1000})
        self.assertEqual(result["storage.temperature_c"]["value"], 45.9)

    @patch.object(nvme, "_controllers", return_value=["/dev/nvme0"])
    @patch.object(nvme, "run_command", return_value=json.dumps({
        "critical_warning": 0, "temperature": 319, "avail_spare": 100,
        "spare_thresh": 5, "percent_used": 4, "data_units_read": 82480236,
        "data_units_written": 69618428, "power_cycles": 1821,
        "power_on_hours": 11900, "unsafe_shutdowns": 387,
        "media_errors": 0, "num_err_log_entries": 0, "ctrl_busy_time": 1801
    }))
    def test_nvme_json_mapping(self, _run, _controllers):
        result = nvme.collect_health({"timeout_ms": 1000})
        self.assertEqual(result["storage.endurance_used_pct"]["value"], 4)
        self.assertEqual(result["storage.available_spare_pct"]["value"], 100)
        self.assertEqual(result["storage.power_on_hours"]["value"], 11900)
        self.assertEqual(result["storage.controllers"]["value"]["devices"][0]["device"], "/dev/nvme0")


if __name__ == "__main__":
    unittest.main()
