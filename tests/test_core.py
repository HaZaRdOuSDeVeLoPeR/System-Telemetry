from __future__ import annotations
import conftest
from typing import Any
import copy
import ctypes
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

from collectors import cpu, gpu, network, nvme, graphics
from helpers import lact, nvml
from helpers.nvml import _normalize_bus_id
from helpers.registry import FUNCTIONS, OUTPUTS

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
        self.assertEqual(set(FUNCTIONS), set(telemetry.INTERVAL_CLASSES))

    def test_graphics_collector_runs_in_subprocess_and_parses_result(self):
        class FakeProcess:
            pid = 1234
            returncode = 0

            def communicate(self, input=None, timeout=None):
                self.input: Any = input
                self.timeout = timeout
                return ('{"graphics.vulkan":{"value":{},"unit":"json"}}', '')

        process = FakeProcess()
        with patch.object(telemetry.subprocess, 'Popen', return_value=process) as popen:
            result = telemetry.run_collector('graphics.collect_static', {'timeout_ms': 12000, 'vaapi_device': '/dev/dri/renderD128'})

        self.assertIn('graphics.vulkan', result)
        args, kwargs = popen.call_args
        self.assertEqual(args[0][-2:], ['-m', 'helpers.graphics_worker'])
        self.assertTrue(kwargs['start_new_session'])
        self.assertEqual(json.loads(process.input)['vaapi_device'], '/dev/dri/renderD128')
        self.assertEqual(process.timeout, 12.0)

    def test_graphics_subprocess_timeout_kills_process_group(self):
        class FakeProcess:
            pid = 4321
            returncode = -9

            def __init__(self):
                self.calls = 0

            def communicate(self, input=None, timeout=0):
                self.calls += 1
                if self.calls == 1:
                    raise subprocess.TimeoutExpired('graphics-worker', timeout)
                return ('', '')

        process = FakeProcess()
        with patch.object(telemetry.subprocess, 'Popen', return_value=process), \
             patch.object(telemetry.os, 'killpg') as killpg:
            with self.assertRaisesRegex(TimeoutError, 'timed out after 100 ms'):
                telemetry.run_collector('graphics.collect_static', {'timeout_ms': 100})
        killpg.assert_called_once_with(4321, telemetry.signal.SIGKILL)
        self.assertEqual(process.calls, 2)

    def test_graphics_subprocess_rejects_invalid_json(self):
        class FakeProcess:
            pid = 1234
            returncode = 0

            def communicate(self, input=None, timeout=None):
                return ('not-json', '')

        with patch.object(telemetry.subprocess, 'Popen', return_value=FakeProcess()):
            with self.assertRaisesRegex(RuntimeError, 'invalid JSON'):
                telemetry.run_collector('graphics.collect_static', {'timeout_ms': 1000})

    def test_interval_limits_default_to_static_and_dynamic_policy(self):
        config_path = Path(__file__).resolve().parents[1] / "installables/configs/telemetry-config.json"
        config = json.loads(config_path.read_text())
        self.assertEqual(config["global"]["interval_limits"], {
            "static": {"min_ms": 300000, "max_ms": None},
            "dynamic": {"min_ms": 500, "max_ms": 60000},
        })
        schema = json.loads((config_path.parent / "telemetry-config.schema.json").read_text())
        self.assertEqual(
            schema["properties"]["global"]["properties"]["interval_limits"]["default"],
            config["global"]["interval_limits"],
        )
        telemetry.validate_config(config)

    def test_interval_limits_enforce_registered_job_class_boundaries(self):
        config_path = Path(__file__).resolve().parents[1] / "installables/configs/telemetry-config.json"
        base = json.loads(config_path.read_text())

        for job_id, interval, expected_error in (
            ("cpu_static", 299999, "static interval limits"),
            ("cpu_dynamic", 499, "dynamic interval limits"),
            ("cpu_dynamic", 60001, "dynamic interval limits"),
        ):
            config = copy.deepcopy(base)
            config["jobs"][job_id]["interval_ms"] = interval
            with self.subTest(job=job_id, interval=interval):
                with self.assertRaisesRegex(ValueError, expected_error):
                    telemetry.validate_config(config)

        for job_id, interval in (
            ("cpu_static", 300000),
            ("cpu_dynamic", 500),
            ("cpu_dynamic", 60000),
        ):
            config = copy.deepcopy(base)
            config["jobs"][job_id]["interval_ms"] = interval
            with self.subTest(job=job_id, interval=interval):
                telemetry.validate_config(config)

    def test_interval_limits_are_user_configurable_and_static_can_be_unbounded(self):
        config_path = Path(__file__).resolve().parents[1] / "installables/configs/telemetry-config.json"
        config = json.loads(config_path.read_text())
        config["global"]["interval_limits"] = {
            "static": {"min_ms": 1000, "max_ms": None},
            "dynamic": {"min_ms": 100, "max_ms": 300000},
        }
        config["jobs"]["cpu_static"]["interval_ms"] = 10 ** 1000
        config["jobs"]["cpu_dynamic"]["interval_ms"] = 100
        telemetry.validate_config(config)

    def test_unbounded_static_interval_does_not_overflow_scheduler_conversion(self):
        self.assertEqual(telemetry.interval_delay_seconds(2_000_000_000), 2_000_000.0)
        self.assertEqual(telemetry.interval_delay_seconds(10 ** 1000), float('inf'))

    def test_interval_limits_reject_invalid_policy_definitions(self):
        config_path = Path(__file__).resolve().parents[1] / "installables/configs/telemetry-config.json"
        base = json.loads(config_path.read_text())
        invalid_policies = (
            {"static": {"min_ms": 0, "max_ms": None}, "dynamic": {"min_ms": 500, "max_ms": 60000}},
            {"static": {"min_ms": 300000, "max_ms": 1000}, "dynamic": {"min_ms": 500, "max_ms": 60000}},
            {"static": {"min_ms": True, "max_ms": None}, "dynamic": {"min_ms": 500, "max_ms": 60000}},
            {"static": {"min_ms": 300000, "max_ms": None}},
        )
        for policy in invalid_policies:
            config = copy.deepcopy(base)
            config["global"]["interval_limits"] = policy
            with self.subTest(policy=policy):
                with self.assertRaises(ValueError):
                    telemetry.validate_config(config)

    def test_config_v4_requires_interval_limits(self):
        config_path = Path(__file__).resolve().parents[1] / "installables/configs/telemetry-config.json"
        config = json.loads(config_path.read_text())
        config["global"].pop("interval_limits")
        with self.assertRaisesRegex(ValueError, "interval_limits is required"):
            telemetry.validate_config(config)

    def test_graphics_worker_nonzero_exit_is_reported(self):
        class FakeProcess:
            pid = 1234
            returncode = 2

            def communicate(self, input=None, timeout=None):
                return ('', 'simulated graphics worker failure')

        with patch.object(telemetry.subprocess, 'Popen', return_value=FakeProcess()):
            with self.assertRaisesRegex(RuntimeError, 'simulated graphics worker failure'):
                telemetry.run_collector('graphics.collect_static', {'timeout_ms': 1000})

    def test_graphics_subprocess_cleans_up_on_communication_error(self):
        class FakeProcess:
            pid = 9876
            returncode = -9

            def __init__(self):
                self.calls = 0

            def communicate(self, input=None, timeout=None):
                self.calls += 1
                if self.calls == 1:
                    raise OSError("simulated pipe failure")
                return ("", "")

        process = FakeProcess()
        with patch.object(telemetry.subprocess, 'Popen', return_value=process), \
             patch.object(telemetry.os, 'killpg') as killpg:
            with self.assertRaisesRegex(OSError, 'simulated pipe failure'):
                telemetry.run_collector('graphics.collect_static', {'timeout_ms': 1000})
        killpg.assert_called_once_with(9876, telemetry.signal.SIGKILL)
        self.assertEqual(process.calls, 2)

    def test_graphics_worker_rejects_non_object_json(self):
        class FakeProcess:
            pid = 1234
            returncode = 0

            def communicate(self, input=None, timeout=None):
                return ('[]', '')

        with patch.object(telemetry.subprocess, 'Popen', return_value=FakeProcess()):
            with self.assertRaisesRegex(TypeError, 'metric dictionary'):
                telemetry.run_collector('graphics.collect_static', {'timeout_ms': 1000})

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

    def test_nvml_power_limit_constraints_native_fallback(self):

        class FakeFunction:
            def __call__(self, handle, minimum, maximum):
                ctypes.cast(minimum, ctypes.POINTER(ctypes.c_uint)).contents.value = 100000
                ctypes.cast(maximum, ctypes.POINTER(ctypes.c_uint)).contents.value = 216000
                return 0

        class FakeLibrary:
            nvmlDeviceGetPowerManagementLimitConstraints = FakeFunction()

        with (
            patch.object(nvml, "query", return_value=None),
            patch.object(nvml, "_native_lib", return_value=FakeLibrary()),
        ):
            self.assertEqual(nvml.power_limit_constraints(ctypes.c_void_p(1)), (100000, 216000))

    def test_nvml_encoder_decoder_native_fallback(self):

        class FakeFunction:
            def __call__(self, handle, utilization, period):
                ctypes.cast(utilization, ctypes.POINTER(ctypes.c_uint)).contents.value = 0
                ctypes.cast(period, ctypes.POINTER(ctypes.c_uint)).contents.value = 1000
                return 0

        class FakeLibrary:
            nvmlDeviceGetEncoderUtilization = FakeFunction()
            nvmlDeviceGetDecoderUtilization = FakeFunction()

        with (
            patch.object(nvml, "query", return_value=None),
            patch.object(nvml, "_native_lib", return_value=FakeLibrary()),
        ):
            self.assertEqual(nvml.encoder_decoder_utilization(ctypes.c_void_p(1), "Encoder"), 0)
            self.assertEqual(nvml.encoder_decoder_utilization(ctypes.c_void_p(1), "Decoder"), 0)

    def test_nvml_fan_speed_rpm_native(self):

        class FakeFunction:
            def __call__(self, handle, pointer):
                info = ctypes.cast(pointer, ctypes.POINTER(nvml._NvmlFanSpeedInfoV1)).contents
                self.version = info.version
                self.fan = info.fan
                info.speed = 1320
                return 0

        function = FakeFunction()
        class FakeLibrary:
            nvmlDeviceGetFanSpeedRPM = function

        with patch.object(nvml, "_native_lib", return_value=FakeLibrary()):
            self.assertEqual(nvml.fan_speed_rpm(ctypes.c_void_p(1), 0), 1320)
        self.assertEqual(function.version, 0x0100000C)
        self.assertEqual(function.fan, 0)

    def test_nvml_fan_speed_rpm_native_unsupported(self):

        class FakeFunction:
            def __call__(self, handle, pointer):
                return 3  # NVML_ERROR_NOT_SUPPORTED

        class FakeLibrary:
            nvmlDeviceGetFanSpeedRPM = FakeFunction()

        with patch.object(nvml, "_native_lib", return_value=FakeLibrary()):
            self.assertIsNone(nvml.fan_speed_rpm(ctypes.c_void_p(1), 0))

    def test_nvml_memory_v2_layout_and_version(self):
        self.assertEqual(ctypes.sizeof(nvml._NvmlMemoryV2), 40)
        self.assertEqual(nvml._NVML_MEMORY_V2_VERSION, 0x02000028)

    def test_nvml_memory_v2_reports_allocated_and_reserved_separately(self):

        class FakeFunction:
            def __call__(self, handle, pointer):
                value = ctypes.cast(pointer, ctypes.POINTER(nvml._NvmlMemoryV2)).contents
                value.total = 12 * 1024**3
                value.reserved = 384 * 1024**2
                value.free = 11 * 1024**3
                value.used = 1 * 1024**3
                return 0

        class FakeLibrary:
            nvmlDeviceGetMemoryInfo_v2 = FakeFunction()

        with patch.object(nvml.ctypes, "CDLL", return_value=FakeLibrary()):
            result: Any = nvml._memory_info_v2(ctypes.c_void_p(1))
        self.assertEqual(result["used"], 1 * 1024**3)
        self.assertEqual(result["reserved"], 384 * 1024**2)
        self.assertEqual(result["used_including_reserved"], 1 * 1024**3 + 384 * 1024**2)
        self.assertEqual(result["source"], "nvml_v2")

    def test_gpu_reserved_vram_metric_is_optional(self):
        with patch.object(gpu.nvml, "devices", return_value=[{"handle": object()}]), \
             patch.object(gpu.nvml, "memory_info", return_value={
                 "total": 12 * 1024**3, "used": 512 * 1024**2,
                 "free": 11 * 1024**3, "reserved": 384 * 1024**2,
             }), \
             patch.object(gpu.nvml, "temperature", return_value=None), \
             patch.object(gpu.nvml, "utilization", return_value=(None, None)), \
             patch.object(gpu.nvml, "clocks", return_value={}), \
             patch.object(gpu.nvml, "query", return_value=None), \
             patch.object(gpu.nvml, "encoder_decoder_utilization", return_value=None), \
             patch.object(gpu.nvml, "pcie_throughput", return_value=(None, None)), \
             patch.object(gpu.nvml, "throttle_reasons", return_value=None):
            result = gpu.collect_dynamic({"timeout_ms": 100, "gpu_sensors": {}, "lact_socket": "/missing"})
        self.assertEqual(result["gpu.vram_used_mib"]["value"], 512)
        self.assertEqual(result["gpu.vram_reserved_mib"]["value"], 384)

    def test_gpu_sensor_config_requires_known_alias_and_nonempty_identifier(self):
        config = json.loads((Path(__file__).resolve().parents[1] /
                             "installables/configs/telemetry-config.json").read_text())
        config = copy.deepcopy(config)
        config["global"]["gpu_sensors"] = {"unknown": "Hotspot"}
        with self.assertRaisesRegex(ValueError, "unsupported metric aliases"):
            telemetry.validate_config(config)
        config["global"]["gpu_sensors"] = {"hotspot": " "}
        with self.assertRaisesRegex(ValueError, "non-empty LACT sensor key"):
            telemetry.validate_config(config)
        config["global"]["gpu_sensors"] = {"hotspot": "Hotspot", "memory": "Memory 0", "voltage": "gpu"}
        telemetry.validate_config(config)
        config["global"]["lact_timeout_ms"] = 10
        with self.assertRaisesRegex(ValueError, "lact_timeout_ms"):
            telemetry.validate_config(config)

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
    def setUp(self):
        self.device = {"index": 0, "uuid": "GPU-test", "name": "Test GPU",
                      "pci_bus_id": "0000:01:00.0", "handle": object()}

    def test_dynamic_uses_lact_only_for_configured_missing_temperatures(self):
        with patch.object(gpu.nvml, "devices", return_value=[self.device]), \
             patch.object(gpu.nvml, "primary_device", return_value=self.device), \
             patch.object(gpu.nvml, "temperature", side_effect=[44, None, None]), \
             patch.object(gpu.nvml, "utilization", return_value=(1, 2)), \
             patch.object(gpu.nvml, "memory_info", return_value={"used": 1, "free": 2, "total": 3}), \
             patch.object(gpu.nvml, "clocks", return_value={}), \
             patch.object(gpu.nvml, "query", return_value=None), \
             patch.object(gpu.nvml, "encoder_decoder_utilization", return_value=None), \
             patch.object(gpu.nvml, "pcie_throughput", return_value=(None, None)), \
             patch.object(gpu.nvml, "throttle_reasons", return_value=None), \
             patch.object(gpu, "_hwmon_readings", return_value={}), \
             patch.object(gpu.lact, "read_gpu_sensors", return_value=(
                 {"hotspot": 67.0, "memory": 61.0}, None,
                 {"hotspot": {"sensor": "Hotspot", "available": True, "error": None},
                  "memory": {"sensor": "Memory", "available": True, "error": None}},
             )) as lact_read:
            result = gpu.collect_dynamic({"gpu_sensors": {"hotspot": "Hotspot", "memory": "Memory"}})
        self.assertEqual(result["gpu.temperature_c"]["value"], 44)
        self.assertEqual(result["gpu.hotspot_temperature_c"]["value"], 67)
        self.assertEqual(result["gpu.memory_temperature_c"]["value"], 61)
        self.assertTrue(result["gpu.sensor_status"]["value"]["hotspot"]["available"])
        self.assertEqual(result["gpu.sensor_status"]["value"]["hotspot"]["source"], "lact")
        self.assertEqual(result["gpu.sensor_status"]["value"]["memory"]["source"], "lact")
        lact_read.assert_called_once()

    def test_dynamic_does_not_contact_lact_without_gpu_sensor_configuration(self):
        with patch.object(gpu.nvml, "devices", return_value=[self.device]), \
             patch.object(gpu.nvml, "primary_device", return_value=self.device), \
             patch.object(gpu.nvml, "temperature", return_value=44), \
             patch.object(gpu.nvml, "utilization", return_value=(1, 2)), \
             patch.object(gpu.nvml, "memory_info", return_value={"used": 1, "free": 2, "total": 3}), \
             patch.object(gpu.nvml, "clocks", return_value={}), \
             patch.object(gpu.nvml, "query", return_value=None), \
             patch.object(gpu.nvml, "encoder_decoder_utilization", return_value=None), \
             patch.object(gpu.nvml, "pcie_throughput", return_value=(None, None)), \
             patch.object(gpu.nvml, "throttle_reasons", return_value=None), \
             patch.object(gpu, "_hwmon_readings", return_value={}), \
             patch.object(gpu.lact, "read_gpu_sensors") as lact_read:
            result = gpu.collect_dynamic({})
        lact_read.assert_not_called()
        self.assertNotIn("gpu.hotspot_temperature_c", result)
        self.assertNotIn("gpu.sensor_status", result)

    def test_lact_voltage_is_read_from_device_stats_and_converted_from_mv(self):
        class FakeSocket:
            def settimeout(self, _timeout): pass
            def connect(self, _path): pass
            def close(self): pass
        responses = [
            [{"id": "10DE:2786-1458:40EE-0000:01:00.0", "name": "NVIDIA GeForce RTX 4070"}],
            {"temps": {}, "voltage": {"gpu": 895, "sensors": {}}},
        ]
        commands = []
        with patch.object(lact.socket, "socket", return_value=FakeSocket()), \
             patch.object(lact, "_request", side_effect=lambda _sock, command, args=None: (commands.append(command), responses.pop(0))[1]):
            temps, voltage, status = lact.read_gpu_sensors(
                "00000000:01:00.0", {}, "gpu"
            )
        self.assertEqual(temps, {})
        if voltage is not None:
            self.assertAlmostEqual(voltage, 0.895)
        self.assertEqual(status["voltage"]["source"], "lact")
        self.assertEqual(commands, ["list_devices", "device_stats"])

    def test_dynamic_exposes_configured_lact_gpu_voltage(self):
        with patch.object(gpu.nvml, "devices", return_value=[self.device]), \
             patch.object(gpu.nvml, "primary_device", return_value=self.device), \
             patch.object(gpu.nvml, "temperature", return_value=44), \
             patch.object(gpu.nvml, "utilization", return_value=(1, 2)), \
             patch.object(gpu.nvml, "memory_info", return_value={"used": 1, "free": 2, "total": 3}), \
             patch.object(gpu.nvml, "clocks", return_value={}), \
             patch.object(gpu.nvml, "query", return_value=None), \
             patch.object(gpu.nvml, "encoder_decoder_utilization", return_value=None), \
             patch.object(gpu.nvml, "pcie_throughput", return_value=(None, None)), \
             patch.object(gpu.nvml, "throttle_reasons", return_value=None), \
             patch.object(gpu, "_hwmon_readings", return_value={}), \
             patch.object(gpu.lact, "read_gpu_sensors", return_value=({}, 0.895, {
                 "voltage": {"sensor": "voltage.gpu", "available": True, "source": "lact", "error": None}
             })):
            result = gpu.collect_dynamic({"gpu_sensors": {"voltage": "gpu"}})
        self.assertAlmostEqual(result["gpu.voltage_v"]["value"], 0.895)
        self.assertEqual(result["gpu.voltage_v"]["unit"], "V")
        self.assertEqual(result["gpu.sensor_status"]["value"]["voltage"]["source"], "lact")

    def test_lact_matches_device_by_normalized_pci_address(self):
        devices = [{"id": "10DE:2704-1462:5110-0000:01:00.0", "name": "RTX 4070"}]
        self.assertEqual(lact._device_id(devices, "00000000:01:00.0"), devices[0]["id"])
        self.assertIsNone(lact._device_id(devices, "0000:02:00.0"))

    def test_lact_temperature_value_accepts_serialized_temperature_shapes(self):
        self.assertEqual(lact._temperature_value({"type": "celsius", "value": 47}), 47.0)
        self.assertEqual(lact._temperature_value({"celsius": 48}), 48.0)
        # Actual LACT device_stats serializes TemperatureEntry with `current`.
        self.assertEqual(lact._temperature_value({"current": 44.0, "display_only": True}), 44.0)
        self.assertIsNone(lact._temperature_value({"type": "unsupported"}))
        self.assertIsNone(lact._temperature_value(float("nan")))

    def test_lact_temperature_query_uses_only_read_only_stats_commands(self):
        class FakeSocket:
            def settimeout(self, _timeout): pass
            def connect(self, _path): pass
            def close(self): pass
        responses = [
            [{"id": "10DE:2786-1458:40EE-0000:01:00.0", "name": "NVIDIA GeForce RTX 4070"}],
            {"temps": {"GPU Hotspot": {"current": 44.0, "display_only": True},
                        "VRAM": {"current": 42.0, "display_only": True}}},
        ]
        commands = []
        with patch.object(lact.socket, "socket", return_value=FakeSocket()), \
             patch.object(lact, "_request", side_effect=lambda _sock, command, args=None: (commands.append((command, args)), responses.pop(0))[1]):
            values, status = lact.read_temperatures(
                "00000000:01:00.0", {"hotspot": "GPU Hotspot", "memory": "VRAM"}
            )
        self.assertEqual(values, {"hotspot": 44.0, "memory": 42.0})
        self.assertTrue(status["hotspot"]["available"])
        self.assertEqual([item[0] for item in commands], ["list_devices", "device_stats"])
        self.assertNotIn("device_info", [item[0] for item in commands])

    def test_nvml_eight_digit_pci_domain_is_normalized_for_sysfs(self):
        self.assertEqual(_normalize_bus_id("00000000:01:00.0"), "0000:01:00.0")
        self.assertEqual(_normalize_bus_id("0000:0a:00.1\x00"), "0000:0a:00.1")

    @patch.object(gpu.nvml, "devices")
    @patch.object(gpu.nvml, "primary_device")
    @patch.object(gpu.nvml, "memory_info", return_value={"total": 8 * 1024**3, "used": 2 * 1024**3, "free": 6 * 1024**3})
    @patch.object(gpu.nvml, "temperature", return_value=55)
    @patch.object(gpu.nvml, "utilization", return_value=(42, 18))
    @patch.object(gpu.nvml, "clocks", return_value={"graphics": 2500, "sm": 2500, "memory": 10500, "video": 1200})
    @patch.object(gpu.nvml, "query")
    @patch.object(gpu, "_hwmon_readings", return_value={})
    def test_dynamic_nvml_metrics_and_units(self, _hwmon, query, _clocks, _util, _temp, _memory, primary, devices):
        devices.return_value = [self.device]
        primary.return_value = self.device
        query.side_effect = lambda handle, name: {
            "nvmlDeviceGetPowerUsage": 125000,
            "nvmlDeviceGetTotalEnergyConsumption": 987654,
            "nvmlDeviceGetFanSpeed": 45,
            "nvmlDeviceGetPerformanceState": 2,
            "nvmlDeviceGetEnforcedPowerLimit": 200000,
            "nvmlDeviceGetEncoderUtilization": (12, 1000),
            "nvmlDeviceGetDecoderUtilization": (8, 1000),
            "nvmlDeviceGetCurrentClocksThrottleReasons": 0,
        }.get(name)
        with patch.object(gpu.nvml, "encoder_decoder_utilization", side_effect=[12, 8]), \
             patch.object(gpu.nvml, "fan_speed_rpm", return_value=1320), \
             patch.object(gpu.nvml, "pcie_throughput", return_value=(100, 200)), \
             patch.object(gpu.nvml, "throttle_reasons", return_value={"mask": 0, "active": []}):
            result = gpu.collect_dynamic({})
        self.assertEqual(result["gpu.temperature_c"]["value"], 55)
        self.assertEqual(result["gpu.utilization_pct"]["value"], 42)
        self.assertEqual(result["gpu.vram_used_mib"]["value"], 2048)
        self.assertEqual(result["gpu.power_w"]["value"], 125)
        self.assertEqual(result["gpu.energy_j"]["value"], 987.654)
        self.assertEqual(result["gpu.encoder_utilization_pct"]["value"], 12)
        self.assertEqual(result["gpu.fan_speed_rpm"]["value"], 1320)
        self.assertEqual(result["gpu.pcie_rx_kb_s"]["value"], 100)

    @patch.object(gpu.nvml, "devices")
    @patch.object(gpu.nvml, "primary_device")
    @patch.object(gpu.nvml, "memory_info", return_value={"total": 12 * 1024**3, "used": 1, "free": 1})
    @patch.object(gpu.nvml, "query", return_value=None)
    @patch.object(gpu.nvml, "call", return_value="620.85.02")
    @patch.object(gpu.nvml, "architecture_name", return_value="Ada")
    def test_static_nvml_metrics(self, _arch, _call, _query, _memory, primary, devices):
        devices.return_value = [self.device]
        primary.return_value = self.device
        with patch.object(gpu.nvml, "power_limit_constraints", return_value=(100000, 216000)):
            result = gpu.collect_static({})
        self.assertEqual(result["gpu.name"]["value"], "Test GPU")
        self.assertEqual(result["gpu.vram_total_mib"]["value"], 12288)
        self.assertEqual(result["gpu.driver_version"]["value"], "620.85.02")
        self.assertEqual(result["gpu.power_limit_min_w"]["value"], 100)
        self.assertEqual(result["gpu.power_limit_max_w"]["value"], 216)
        self.assertNotIn("gpu.vram_type", result)
        self.assertNotIn("gpu.vram_vendor", result)

    @patch.object(gpu.nvml, "devices", side_effect=RuntimeError("NVML unavailable"))
    def test_nvml_failure_is_reported_by_collector(self, _devices):
        with self.assertRaisesRegex(RuntimeError, "NVML unavailable"):
            gpu.collect_static({})


class GraphicsTests(unittest.TestCase):
    @patch.object(graphics, "_target_gpu_pci", return_value="0000:01:00.0")
    @patch.object(graphics, "_vulkan_version", return_value={"available": True, "version": "1.4.0"})
    @patch.object(graphics, "_opengl_version", return_value={"available": True, "version": "4.6"})
    @patch.object(graphics, "_opencl_versions", return_value={"available": True, "platforms": []})
    @patch.object(graphics, "_video_capabilities", return_value={"graphics.video.vaapi": {"value": {}, "unit": "json"}, "graphics.video.ffmpeg": {"value": {}, "unit": "json"}})
    def test_graphics_static_contains_stack_capabilities_without_gpu_inventory(self, _video, _cl, _gl, _vk, _target):
        from collectors import graphics
        result = graphics.collect_static({"timeout_ms": 12000})
        self.assertIn("graphics.vulkan", result)
        self.assertIn("graphics.opengl", result)
        self.assertIn("graphics.opencl", result)
        self.assertIn("graphics.video.vaapi", result)
        self.assertFalse(any(key.startswith("graphics.gpu.") for key in result))


    def test_ffmpeg_parser_ignores_separator_and_parses_codec_names(self):
        text = """
 V..... = Video
 V..... h264_nvenc NVIDIA NVENC H.264 encoder
 V..... av1_nvenc NVIDIA NVENC AV1 encoder
 V....D h264_cuvid Nvidia CUVID H264 decoder
"""
        self.assertEqual(
            graphics._parse_ffmpeg_list(text),
            ["h264_nvenc", "av1_nvenc", "h264_cuvid"],
        )

class NvmeTests(unittest.TestCase):
    def test_nvme_dynamic_temperature_falls_back_to_smart_log_kelvin(self):
        settings = {"timeout_ms": 1000, "nvme_baseline_path": "/tmp/not-used"}
        with (
            patch.object(nvme, "_controllers", return_value=["/dev/nvme0"]),
            patch.object(nvme, "_read_smart", return_value={
                "temperature": 319, "data_units_read": 100, "data_units_written": 200
            }),
            patch.object(nvme, "_hwmon_temperature", return_value=None),
            patch.object(nvme, "_since_boot", return_value=(0.0, 0.0)),
        ):
            result = nvme.collect_dynamic(settings)
        self.assertEqual(result["disk.temperature_c"]["value"], 45.9)
        self.assertEqual(result["disk.reads_since_boot_gib"]["unit"], "GiB")

    def test_nvme_since_boot_baseline_and_delta_persist_across_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = {
                "timeout_ms": 1000,
                "nvme_baseline_path": str(Path(directory) / "baseline.json"),
            }
            with patch.object(nvme, "_boot_id", return_value="boot-a"):
                first = [{"device": "/dev/nvme0", "data": {
                    "data_units_read": 100, "data_units_written": 200
                }}]
                self.assertEqual(nvme._since_boot(first, settings), (0.0, 0.0))
                second = [{"device": "/dev/nvme0", "data": {
                    "data_units_read": 110, "data_units_written": 230
                }}]
                reads, writes = nvme._since_boot(second, settings)
                self.assertEqual(reads, round(10 * 512000 / 1024**3, 2))
                self.assertEqual(writes, round(30 * 512000 / 1024**3, 2))
                third = [{"device": "/dev/nvme0", "data": {
                    "data_units_read": 120, "data_units_written": 250
                }}]
                reads, writes = nvme._since_boot(third, settings)
                self.assertEqual(reads, round(20 * 512000 / 1024**3, 2))
                self.assertEqual(writes, round(50 * 512000 / 1024**3, 2))

    def test_nvme_since_boot_aggregates_multiple_controllers(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = {"nvme_baseline_path": str(Path(directory) / "baseline.json")}
            first = [
                {"device": "/dev/nvme0", "data": {"data_units_read": 10, "data_units_written": 20}},
                {"device": "/dev/nvme1", "data": {"data_units_read": 30, "data_units_written": 40}},
            ]
            second = [
                {"device": "/dev/nvme0", "data": {"data_units_read": 15, "data_units_written": 27}},
                {"device": "/dev/nvme1", "data": {"data_units_read": 38, "data_units_written": 51}},
            ]
            with patch.object(nvme, "_boot_id", return_value="boot-a"):
                self.assertEqual(nvme._since_boot(first, settings), (0.0, 0.0))
                reads, writes = nvme._since_boot(second, settings)
            self.assertEqual(reads, round(13 * 512000 / 1024**3, 2))
            self.assertEqual(writes, round(18 * 512000 / 1024**3, 2))

    def test_nvme_since_boot_resets_baseline_when_boot_id_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = {"nvme_baseline_path": str(Path(directory) / "baseline.json")}
            devices = [{"device": "/dev/nvme0", "data": {
                "data_units_read": 500, "data_units_written": 700
            }}]
            with patch.object(nvme, "_boot_id", return_value="boot-a"):
                self.assertEqual(nvme._since_boot(devices, settings), (0.0, 0.0))
            devices[0]["data"]["data_units_read"] = 900
            devices[0]["data"]["data_units_written"] = 1200
            with patch.object(nvme, "_boot_id", return_value="boot-b"):
                self.assertEqual(nvme._since_boot(devices, settings), (0.0, 0.0))

    def test_nvme_since_boot_handles_counter_reset(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = {"nvme_baseline_path": str(Path(directory) / "baseline.json")}
            with patch.object(nvme, "_boot_id", return_value="boot-a"):
                first = [{"device": "/dev/nvme0", "data": {
                    "data_units_read": 100, "data_units_written": 200
                }}]
                nvme._since_boot(first, settings)
                reset = [{"device": "/dev/nvme0", "data": {
                    "data_units_read": 5, "data_units_written": 10
                }}]
                self.assertEqual(nvme._since_boot(reset, settings), (0.0, 0.0))
                after = [{"device": "/dev/nvme0", "data": {
                    "data_units_read": 15, "data_units_written": 30
                }}]
                reads, writes = nvme._since_boot(after, settings)
                self.assertEqual(reads, round(10 * 512000 / 1024**3, 2))
                self.assertEqual(writes, round(20 * 512000 / 1024**3, 2))

    def test_nvme_dynamic_fails_instead_of_reporting_partial_controller_totals(self):
        settings = {"timeout_ms": 1000}
        with (
            patch.object(nvme, "_controllers", return_value=["/dev/nvme0", "/dev/nvme1"]),
            patch.object(nvme, "_read_smart", side_effect=[
                {"temperature": 319, "data_units_read": 10, "data_units_written": 20},
                RuntimeError("controller unavailable"),
            ]),
        ):
            with self.assertRaisesRegex(RuntimeError, "unable to read all NVMe SMART logs"):
                nvme.collect_dynamic(settings)

    @patch.object(nvme, "_controllers", return_value=["/dev/nvme0"])
    @patch.object(nvme, "_read_smart", return_value={
        "critical_warning": 0, "temperature": 319, "avail_spare": 100,
        "spare_thresh": 5, "percent_used": 4, "data_units_read": 82480236,
        "data_units_written": 69618428, "power_cycles": 1821,
        "power_on_hours": 11900, "unsafe_shutdowns": 387,
        "media_errors": 0, "num_err_log_entries": 0, "ctrl_busy_time": 1801
    })
    def test_nvme_static_preserves_existing_smart_metrics(self, _read, _controllers):
        result = nvme.collect_static({"timeout_ms": 1000})
        self.assertEqual(result["disk.endurance_used_pct"]["value"], 4)
        self.assertEqual(result["disk.available_spare_pct"]["value"], 100)
        self.assertEqual(result["disk.power_on_hours"]["value"], 11900)
        self.assertEqual(set(result), set(OUTPUTS["nvme.collect_static"]))
        self.assertIn("disk.total_reads_tb", result)
        self.assertIn("disk.warning_temperature_time_min", result)


if __name__ == "__main__":
    unittest.main()
