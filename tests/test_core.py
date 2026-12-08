from __future__ import annotations
import conftest
import copy
import json
import socket
import subprocess
import sys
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


    def test_unconfigured_optional_metrics_are_removed_from_cache(self):
        cache = {"metrics": {
            "cpu.temperature_c": {"value": 55.0, "unit": "°C", "stale": False}
        }}
        result = {
            "cpu.utilization_pct": {"value": 10.0, "unit": "%"},
            "cpu.frequency_mhz": {"value": 3500.0, "unit": "MHz"},
            "cpu.sensor_status": {"value": {}, "unit": "json"},
        }
        telemetry.commit_job(
            cache, "cpu_dynamic", "cpu.collect_dynamic", result,
            100.0, 101.0, 5000, 0.0, 1.0
        )
        self.assertNotIn("cpu.temperature_c", cache["metrics"])
        self.assertEqual(cache["metrics"]["cpu.utilization_pct"]["value"], 10.0)

    def test_cpu_sensor_config_requires_known_alias_and_nonempty_identifier(self):
        config = json.loads((Path(__file__).resolve().parents[1] /
                             "installables/configs/telemetry-config.json").read_text())
        config = copy.deepcopy(config)
        config["global"]["cpu_sensors"] = {"unknown": "chip.label.temp1_input"}
        with self.assertRaisesRegex(ValueError, "unsupported metric aliases"):
            telemetry.validate_config(config)
        config["global"]["cpu_sensors"] = {"temperature": " "}
        with self.assertRaisesRegex(ValueError, "non-empty sensor identifier"):
            telemetry.validate_config(config)
        config["global"]["cpu_sensors"] = {
            "power": {"sensor": "chip.energy", "sensor-type": "energy", "unit": "J"}
        }
        telemetry.validate_config(config)
        config["global"]["cpu_sensors"]["power"]["unit"] = "W"
        with self.assertRaisesRegex(ValueError, "unit must be one of"):
            telemetry.validate_config(config)
        config["global"]["cpu_sensors"] = {
            "power": {"sensor": "chip.energy", "sensor-type": "watts", "unit": "W"}
        }
        with self.assertRaisesRegex(ValueError, "sensor-type must be"):
            telemetry.validate_config(config)


    def test_cpu_sampling_intervals_are_validated(self):
        config_path = (
            Path(__file__).resolve().parents[1]
            / "installables/configs/telemetry-config.json"
        )
        base = json.loads(config_path.read_text())
        for key in ("cpu_utilization_sample_ms", "cpu_power_sample_ms"):
            config = copy.deepcopy(base)
            config["global"][key] = 24
            with self.subTest(key=key, value=24):
                with self.assertRaisesRegex(ValueError, f"global.{key}"):
                    telemetry.validate_config(config)

            config = copy.deepcopy(base)
            config["global"][key] = 1001
            with self.subTest(key=key, value=1001):
                with self.assertRaisesRegex(ValueError, f"global.{key}"):
                    telemetry.validate_config(config)


class CliTests(unittest.TestCase):
    def test_list_jobs_shows_unconfigured_registered_functions(self):
        project = Path(__file__).resolve().parents[1]
        config = json.loads((project / "installables/configs/telemetry-config.json").read_text())
        config["jobs"].pop("sensors_readings")
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.json"
            config_path.write_text(json.dumps(config))
            completed = subprocess.run(
                [sys.executable, str(project / "telemetry.py"),
                 "--config", str(config_path), "--list-jobs"],
                capture_output=True, text=True, check=True,
            )
        self.assertIn("cpu_static", completed.stdout)
        self.assertIn("Registered functions not configured:", completed.stdout)
        self.assertIn("sensors.collect_readings", completed.stdout)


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
    def test_dynamic_skips_sensor_query_when_no_sensor_is_configured(self):
        with patch.object(cpu, "_collect_utilization", return_value=12.5), \
             patch.object(cpu, "_collect_current_frequency", return_value=4200.0), \
             patch.object(cpu, "_read_sensor_snapshot") as read_sensors:
            result = cpu.collect_dynamic({"cpu_sensors": {}, "cpu_utilization_sample_ms": 500})
        read_sensors.assert_not_called()
        self.assertEqual(result["cpu.utilization_pct"]["value"], 12.5)
        self.assertEqual(result["cpu.frequency_mhz"]["value"], 4200.0)
        self.assertEqual(result["cpu.sensor_status"]["value"], {})

    def test_dynamic_reads_only_exactly_configured_sensor_identifiers(self):
        snapshot = {
            "chip-A": {"CPU label": {"temp1_input": 52.25}},
            "chip-B": {"unrelated": {"temp1_input": 88.0}},
        }
        settings = {
            "timeout_ms": 1000,
            "cpu_utilization_sample_ms": 500,
            "cpu_sensors": {"temperature": "chip-A.CPU label.temp1_input"},
        }
        with patch.object(cpu, "_collect_utilization", return_value=20.0), \
             patch.object(cpu, "_collect_current_frequency", return_value=3900.0), \
             patch.object(cpu, "_read_sensor_snapshot", return_value=snapshot) as read_sensors:
            result = cpu.collect_dynamic(settings)
        read_sensors.assert_called_once_with(1000)
        self.assertEqual(result["cpu.temperature_c"]["value"], 52.25)
        self.assertEqual(result["cpu.sensor_status"]["value"]["temperature"]["sensor"],
                         "chip-A.CPU label.temp1_input")

    def test_dynamic_reports_configured_but_missing_sensor_as_null(self):
        settings = {
            "timeout_ms": 1000, "cpu_utilization_sample_ms": 500,
            "cpu_sensors": {"temperature": "missing.chip.sensor.temp1_input"},
        }
        with patch.object(cpu, "_collect_utilization", return_value=1.0), \
             patch.object(cpu, "_collect_current_frequency", return_value=None), \
             patch.object(cpu, "_read_sensor_snapshot", return_value={}):
            result = cpu.collect_dynamic(settings)
        self.assertIsNone(result["cpu.temperature_c"]["value"])
        self.assertFalse(result["cpu.sensor_status"]["value"]["temperature"]["available"])

    def test_sensor_command_failure_does_not_discard_cpu_dynamic_metrics(self):
        settings = {
            "timeout_ms": 1000, "cpu_utilization_sample_ms": 500,
            "cpu_sensors": {"temperature": "chip.label.temp1_input"},
        }
        with patch.object(cpu, "_collect_utilization", return_value=8.0), \
             patch.object(cpu, "_collect_current_frequency", return_value=3100.0), \
             patch.object(cpu, "_read_sensor_snapshot", side_effect=RuntimeError("sensors unavailable")):
            result = cpu.collect_dynamic(settings)
        self.assertEqual(result["cpu.utilization_pct"]["value"], 8.0)
        self.assertIsNone(result["cpu.temperature_c"]["value"])
        self.assertIn("sensors unavailable",
                      result["cpu.sensor_status"]["value"]["temperature"]["error"])

    def test_utilization_and_energy_sampling_run_concurrently(self):
        settings = {
            "timeout_ms": 1000,
            "cpu_utilization_sample_ms": 500,
            "cpu_power_sample_ms": 500,
            "cpu_sensors": {
                "power": {"sensor": "chip.Es0.energy_input", "sensor-type": "energy", "unit": "J"}
            },
        }
        both_started = threading.Barrier(2)
        snapshots = [
            {"chip": {"Es0": {"energy_input": 1000.0}}},
            {"chip": {"Es0": {"energy_input": 1001.0}}},
        ]
        snapshot_lock = threading.Lock()
        snapshot_index = {"value": 0}

        def utilization_sampler(sample_ms):
            both_started.wait(timeout=2)
            return 15.0

        def sensor_sampler(timeout_ms):
            # The first sensor read must overlap the utilization sampler. If the
            # collector runs the samplers sequentially, this barrier times out.
            with snapshot_lock:
                index = snapshot_index["value"]
                snapshot_index["value"] += 1
            if index == 0:
                both_started.wait(timeout=2)
            return snapshots[index]

        with patch.object(cpu, "_collect_utilization", side_effect=utilization_sampler), \
             patch.object(cpu, "_collect_current_frequency", return_value=4000.0), \
             patch.object(cpu, "_read_sensor_snapshot", side_effect=sensor_sampler), \
             patch.object(cpu.time, "sleep"):
            result = cpu.collect_dynamic(settings)

        self.assertEqual(result["cpu.utilization_pct"]["value"], 15.0)
        self.assertEqual(result["cpu.power_w"]["value"] is not None, True)
        self.assertEqual(snapshot_index["value"], 2)

    def test_energy_counter_is_converted_using_configured_sample_interval(self):
        settings = {
            "timeout_ms": 1000,
            "cpu_utilization_sample_ms": 500,
            "cpu_power_sample_ms": 500,
            "cpu_sensors": {
                "power": {"sensor": "chip.Es0.energy_input", "sensor-type": "energy", "unit": "J"}
            },
        }
        first = {"chip": {"Es0": {"energy_input": 1000.0}}}
        second = {"chip": {"Es0": {"energy_input": 3000.0}}}
        with patch.object(cpu, "_collect_utilization", return_value=10.0), \
             patch.object(cpu, "_collect_current_frequency", return_value=4000.0), \
             patch.object(cpu, "_read_sensor_snapshot", side_effect=[first, second]) as read_sensors, \
             patch.object(cpu.time, "sleep") as sleep, \
             patch.object(cpu.time, "monotonic", side_effect=[10.0, 10.5]):
            result = cpu.collect_dynamic(settings)

        self.assertEqual(result["cpu.power_w"]["value"], 4000.0)
        power_status = result["cpu.sensor_status"]["value"]["power"]
        self.assertEqual(power_status["calculation_status"], "calculated")
        self.assertEqual(power_status["sample_interval_ms"], 500.0)
        self.assertEqual(read_sensors.call_count, 2)
        sleep.assert_called_once_with(0.5)
        self.assertNotIn("_cpu_energy_state", result)

    def test_energy_counter_decrease_between_samples_is_reported(self):
        settings = {
            "timeout_ms": 1000,
            "cpu_power_sample_ms": 500,
            "cpu_sensors": {
                "power": {"sensor": "chip.Es0.energy_input", "sensor-type": "energy", "unit": "kJ"}
            },
        }
        first = {"chip": {"Es0": {"energy_input": 5.0}}}
        second = {"chip": {"Es0": {"energy_input": 1.0}}}
        with patch.object(cpu, "_collect_utilization", return_value=1.0), \
             patch.object(cpu, "_collect_current_frequency", return_value=None), \
             patch.object(cpu, "_read_sensor_snapshot", side_effect=[first, second]), \
             patch.object(cpu.time, "sleep"), \
             patch.object(cpu.time, "monotonic", side_effect=[10.0, 10.5]):
            result = cpu.collect_dynamic(settings)

        self.assertIsNone(result["cpu.power_w"]["value"])
        self.assertEqual(
            result["cpu.sensor_status"]["value"]["power"]["calculation_status"],
            "counter_reset",
        )

    def test_missing_second_energy_sample_does_not_publish_power(self):
        settings = {
            "timeout_ms": 1000,
            "cpu_power_sample_ms": 500,
            "cpu_sensors": {
                "power": {"sensor": "chip.Es0.energy_input", "sensor-type": "energy", "unit": "J"}
            },
        }
        first = {"chip": {"Es0": {"energy_input": 1000.0}}}
        with patch.object(cpu, "_collect_utilization", return_value=1.0), \
             patch.object(cpu, "_collect_current_frequency", return_value=None), \
             patch.object(cpu, "_read_sensor_snapshot", side_effect=[first, {}]), \
             patch.object(cpu.time, "sleep"), \
             patch.object(cpu.time, "monotonic", side_effect=[10.0, 10.5]):
            result = cpu.collect_dynamic(settings)

        power_status = result["cpu.sensor_status"]["value"]["power"]
        self.assertIsNone(result["cpu.power_w"]["value"])
        self.assertFalse(power_status["available"])
        self.assertEqual(power_status["calculation_status"], "unavailable")
        self.assertEqual(power_status["error"], "second energy sample was unavailable")

    def test_second_energy_read_failure_preserves_other_sensor_metrics(self):
        settings = {
            "timeout_ms": 1000,
            "cpu_power_sample_ms": 250,
            "cpu_sensors": {
                "temperature": "chip.CPU.temp1_input",
                "power": {"sensor": "chip.Es0.energy_input", "sensor-type": "energy", "unit": "J"},
            },
        }
        first = {
            "chip": {
                "CPU": {"temp1_input": 61.0},
                "Es0": {"energy_input": 1000.0},
            }
        }
        with patch.object(cpu, "_collect_utilization", return_value=1.0), \
             patch.object(cpu, "_collect_current_frequency", return_value=None), \
             patch.object(cpu, "_read_sensor_snapshot", side_effect=[first, RuntimeError("second read failed")]), \
             patch.object(cpu.time, "sleep") as sleep, \
             patch.object(cpu.time, "monotonic", return_value=10.0):
            result = cpu.collect_dynamic(settings)

        self.assertEqual(result["cpu.temperature_c"]["value"], 61.0)
        self.assertIsNone(result["cpu.power_w"]["value"])
        self.assertIn(
            "second read failed",
            result["cpu.sensor_status"]["value"]["power"]["error"],
        )
        self.assertTrue(result["cpu.sensor_status"]["value"]["temperature"]["available"])
        sleep.assert_called_once_with(0.25)

    def test_energy_sample_interval_must_be_positive(self):
        settings = {
            "timeout_ms": 1000,
            "cpu_power_sample_ms": 500,
            "cpu_sensors": {
                "power": {"sensor": "chip.Es0.energy_input", "sensor-type": "energy", "unit": "J"}
            },
        }
        snapshot = {"chip": {"Es0": {"energy_input": 1000.0}}}
        with patch.object(cpu, "_collect_utilization", return_value=1.0), \
             patch.object(cpu, "_collect_current_frequency", return_value=None), \
             patch.object(cpu, "_read_sensor_snapshot", side_effect=[snapshot, snapshot]), \
             patch.object(cpu.time, "sleep"), \
             patch.object(cpu.time, "monotonic", side_effect=[10.0, 10.0]):
            result = cpu.collect_dynamic(settings)

        power_status = result["cpu.sensor_status"]["value"]["power"]
        self.assertIsNone(result["cpu.power_w"]["value"])
        self.assertEqual(power_status["calculation_status"], "invalid_interval")

    def test_wattage_sensor_is_converted_directly_without_sampling_delay(self):
        settings = {
            "timeout_ms": 1000,
            "cpu_power_sample_ms": 500,
            "cpu_sensors": {
                "power": {"sensor": "chip.label.power_input", "sensor-type": "wattage", "unit": "mW"}
            },
        }
        snapshot = {"chip": {"label": {"power_input": 125000.0}}}
        with patch.object(cpu, "_collect_utilization", return_value=1.0), \
             patch.object(cpu, "_collect_current_frequency", return_value=None), \
             patch.object(cpu, "_read_sensor_snapshot", return_value=snapshot) as read_sensors, \
             patch.object(cpu.time, "sleep") as sleep:
            result = cpu.collect_dynamic(settings)

        self.assertEqual(result["cpu.power_w"]["value"], 125.0)
        read_sensors.assert_called_once_with(1000)
        sleep.assert_not_called()
        power_status = result["cpu.sensor_status"]["value"]["power"]
        self.assertEqual(power_status["calculation_status"], "direct")
        self.assertTrue(power_status["available"])
        self.assertIsNone(power_status["error"])
        self.assertNotIn("sample_interval_ms", power_status)
        self.assertNotIn("_cpu_energy_state", result)

    def test_static_reports_generic_cpu_information_and_cache_sizes(self):
        records = [
            {"model name": "Example CPU", "vendor_id": "ExampleVendor",
             "physical id": "0", "core id": "0", "cpu family": "6",
             "model": "1", "stepping": "2", "microcode": "0x123"},
            {"model name": "Example CPU", "vendor_id": "ExampleVendor",
             "physical id": "0", "core id": "1"},
        ]
        with patch.object(cpu, "_read_cpuinfo", return_value=records), \
             patch.object(cpu, "_collect_cache_totals", return_value={1: 65536, 2: 524288, 3: 8388608}), \
             patch.object(cpu, "_collect_topology", return_value=(None, None)), \
             patch.object(cpu, "_collect_frequency_limits", return_value=(800.0, 5000.0)):
            result = cpu.collect_static({})
        self.assertEqual(result["cpu.name"]["value"], "Example CPU")
        self.assertEqual(result["cpu.logical_cores"]["value"], 2)
        self.assertEqual(result["cpu.physical_cores"]["value"], 2)
        self.assertEqual(result["cpu.cache_l3_bytes"]["value"], 8388608)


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
        if command == "device_info":
            self.assertEqual(args, {"id": "10DE:2684-0000:01:00.0"})
            return {
                "vbios_version": "95.04.3E.08.2A",
                "drm_info": {
                    "family_name": "Ada",
                    "vram_type": "GDDR6x",
                    "vram_vendor": "Micron",
                },
            }
        if command == "device_stats":
            self.assertEqual(args, {"id": "10DE:2684-0000:01:00.0"})
            return {
                "busy_percent": 42,
                "temps": {
                    "edge": {"value": 51.5, "primary": True},
                    "hotspot": {"value": 63.0, "primary": True},
                    "vram": {"value": 58.0, "primary": True},
                    "chip": {"value": 55.0, "primary": False},
                },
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
        supplementary = result["gpu.sensors"]["value"]["10DE:2684-0000:01:00.0"]
        self.assertEqual(supplementary, {
            "hotspot": {"value": 63.0, "unit": "°C"},
            "vram": {"value": 58.0, "unit": "°C"},
        })
        self.assertEqual(result["gpu.power_limit_w"]["value"], 250.0)
        self.assertNotIn("gpu.devices", result)
        self.assertIsNone(result["gpu.encoder_utilization_pct"]["value"])

    def test_lact_static_metrics(self):
        with self._session_patch():
            result = gpu.collect_static({"timeout_ms": 1000})
        self.assertEqual(result["gpu.name"]["value"], "GeForce RTX")
        self.assertEqual(result["gpu.architecture"]["value"], "Ada")
        self.assertEqual(result["gpu.vbios_version"]["value"], "95.04.3E.08.2A")
        self.assertEqual(result["gpu.vram_total_mib"]["value"], 12)
        self.assertEqual(result["gpu.vram_type"]["value"], "GDDR6x")
        self.assertEqual(result["gpu.vram_vendor"]["value"], "Micron")
        self.assertNotIn("gpu.power_limit_w", result)
        self.assertIsNone(result["gpu.power_limit_min_w"]["value"])
        self.assertIsNone(result["gpu.power_limit_max_w"]["value"])
        self.assertIsNone(result["gpu.power_limit_default_w"]["value"])

    def test_lact_static_optional_metadata_can_be_unavailable(self):
        with self._session_patch(), patch.object(gpu, "_device_info", return_value={}):
            result = gpu.collect_static({"timeout_ms": 1000})
        self.assertEqual(result["gpu.vram_total_mib"]["value"], 12)
        self.assertNotIn("gpu.power_limit_w", result)
        for key in (
            "gpu.architecture", "gpu.vbios_version",
            "gpu.vram_type", "gpu.vram_vendor",
            "gpu.power_limit_min_w", "gpu.power_limit_max_w",
            "gpu.power_limit_default_w",
        ):
            self.assertIsNone(result[key]["value"])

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
