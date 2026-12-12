import ctypes
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(ROOT))

from collectors import gpu


class NVMLABITests(unittest.TestCase):
    def test_versioned_memory_and_fan_structures_match_expected_abi(self):
        self.assertEqual(ctypes.sizeof(gpu._NvmlMemoryV2), 40)
        self.assertEqual(gpu._NvmlMemoryV2.total.offset, 8)
        self.assertEqual(gpu._NvmlMemoryV2.reserved.offset, 16)
        self.assertEqual(gpu._NvmlMemoryV2.free.offset, 24)
        self.assertEqual(gpu._NvmlMemoryV2.used.offset, 32)
        self.assertEqual(gpu._NVML_MEMORY_V2_VERSION, 40 | (2 << 24))
        self.assertEqual(ctypes.sizeof(gpu._NvmlFanSpeedInfoV1), 12)
        self.assertEqual(gpu._NVML_FAN_SPEED_INFO_V1_VERSION, 12 | (1 << 24))


class NVAPIAccessTests(unittest.TestCase):
    def test_decodes_all_six_memory_chip_temperatures_and_voltage_units(self):
        access = gpu.NVAPIAccess()
        access._initialized = True
        access._handles = [ctypes.c_void_p(1)]

        def thermal(_handle, buffer):
            self.assertEqual(len(buffer), 168)
            version, mask = struct.unpack_from("<II", buffer, 0)
            self.assertEqual(version, 168 | (2 << 16))
            self.assertEqual(mask, 0xFF)
            values = [37, 61, 47, 48, 49, 50, 51, 52]
            ctypes.memmove(ctypes.addressof(buffer) + 40, struct.pack("<8i", *(v * 256 for v in values)), 32)
            return 0

        def voltage(_handle, buffer):
            ctypes.memmove(ctypes.addressof(buffer) + 40, struct.pack("<I", 925000), 4)
            return 0

        access._thermal_function = thermal
        access._voltage_function = voltage
        result = access.read(0)

        self.assertEqual(result["core_temp_c"], 37.0)
        self.assertEqual(result["hotspot_temp_c"], 61.0)
        self.assertEqual(result["memory_chip_temps_c"], [47.0, 48.0, 49.0, 50.0, 51.0, 52.0])
        self.assertEqual(result["memory_temp_c"], 52.0)
        self.assertEqual(result["core_voltage_v"], 0.925)
        self.assertTrue(result["status"]["nvapi_available"])
        self.assertTrue(result["status"]["memory_chip_5_available"])

    def test_falls_back_to_thermal_v1_when_v2_is_unavailable(self):
        access = gpu.NVAPIAccess()
        access._initialized = True
        access._handles = [ctypes.c_void_p(1)]
        calls = []

        def thermal(_handle, buffer):
            version, mask = struct.unpack_from("<II", buffer, 0)
            calls.append((version, mask))
            if version == (168 | (2 << 16)):
                return 1
            ctypes.memmove(ctypes.addressof(buffer) + 40, struct.pack("<iii", 38 * 256, 62 * 256, 49 * 256), 12)
            return 0

        access._thermal_function = thermal
        access._voltage_function = None
        result = access.read(0)
        self.assertEqual(calls, [(168 | (2 << 16), 0xFF), (60 | (1 << 16), 0x7)])
        self.assertEqual(result["memory_temp_c"], 49.0)
        self.assertEqual(result["memory_chip_temps_c"], [49.0, None, None, None, None, None])
        self.assertTrue(result["status"]["memory_chip_0_available"])
        self.assertFalse(result["status"]["memory_chip_1_available"])

    def test_rejects_implausible_sensor_values(self):
        self.assertIsNone(gpu.NVAPIAccess._temperature(0))
        self.assertIsNone(gpu.NVAPIAccess._temperature(-256))
        self.assertIsNone(gpu.NVAPIAccess._temperature(151 * 256))
        self.assertEqual(gpu.NVAPIAccess._temperature(42 * 256), 42.0)


class GPUCollectorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.sys = self.root / "sys"
        self.device = self.sys / "devices/pci0000:00/0000:00:01.1/0000:01:00.0"
        self.device.mkdir(parents=True)
        (self.sys / "bus/pci/devices").mkdir(parents=True)
        (self.sys / "bus/pci/devices/0000:01:00.0").symlink_to(self.device)
        self.bridge = self.sys / "devices/pci0000:00/0000:00:01.1"
        self.bridge.mkdir(parents=True, exist_ok=True)
        (self.sys / "bus/pci/devices/0000:00:01.1").symlink_to(self.bridge)
        self.write(self.device / "vendor", "0x10de")
        self.write(self.device / "device", "0x2786")
        self.write(self.device / "subsystem_vendor", "0x1458")
        self.write(self.device / "subsystem_device", "0x40ee")
        self.write(self.device / "class", "0x030000")
        self.write(self.device / "revision", "0xa1")
        self.write(self.device / "numa_node", "-1")
        self.write(self.device / "current_link_speed", "2.5 GT/s PCIe")
        self.write(self.device / "current_link_width", "16")
        self.write(self.device / "max_link_speed", "16.0 GT/s PCIe")
        self.write(self.device / "max_link_width", "16")
        self.write(self.device / "power_state", "D0")
        self.write(self.device / "enable", "1")
        self.write(self.bridge / "vendor", "0x1022")
        self.write(self.bridge / "device", "0x14db")
        self.write(self.bridge / "current_link_speed", "2.5 GT/s PCIe")
        self.write(self.bridge / "current_link_width", "16")
        self.write(self.bridge / "max_link_speed", "8.0 GT/s PCIe")
        self.write(self.bridge / "max_link_width", "16")
        self.collector = gpu.GPUCollector(self.sys)

    def tearDown(self):
        self.collector.close()
        self.temp.cleanup()

    @staticmethod
    def write(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)

    def test_rejects_invalid_device_selection_settings(self):
        with self.assertRaisesRegex(ValueError, "gpu_index"):
            gpu.collect_gpu_metric({"gpu_index": -1, "metric": {"name": "gpu_telemetry"}})
        with self.assertRaisesRegex(ValueError, "pci_bus_id"):
            gpu.collect_gpu_metric({"pci_bus_id": "not-a-bdf", "metric": {"name": "gpu_telemetry"}})

    def test_bus_id_normalization(self):
        self.assertEqual(gpu._normalize_bus_id("00000000:01:00.0"), "0000:01:00.0")
        self.assertEqual(gpu._normalize_bus_id(b"0000:01:00.0\x00"), "0000:01:00.0")

    def test_pcie_metadata_distinguishes_gpu_and_upstream_bridge(self):
        info = self.collector.pcie_info("0000:01:00.0", None)
        self.assertEqual(info["vendor_id"], "0x10de")
        self.assertEqual(info["device_id"], "0x2786")
        self.assertEqual(info["max_link_speed"], "16.0 GT/s PCIe")
        self.assertEqual(info["upstream_bridge"]["bus_id"], "0000:00:01.1")
        self.assertEqual(info["upstream_bridge"]["vendor_id"], "0x1022")
        self.assertEqual(info["upstream_bridge"]["max_link_speed"], "8.0 GT/s PCIe")

    def test_hwmon_sensor_catalogue_preserves_labels_and_units(self):
        hwmon = self.device / "hwmon/hwmon0"
        hwmon.mkdir(parents=True)
        self.write(hwmon / "name", "nvidia")
        self.write(hwmon / "temp1_label", "GPU Core")
        self.write(hwmon / "temp1_input", "42500")
        self.write(hwmon / "fan1_input", "1200")
        self.write(hwmon / "power1_average", "12500000")
        values = self.collector.hwmon_readings("0000:01:00.0")
        self.assertEqual(values["nvidia.GPU Core"], {"value": 42.5, "unit": "°C"})
        self.assertEqual(values["nvidia.fan1_input"], {"value": 1200, "unit": "RPM"})
        self.assertEqual(values["nvidia.power1_average"], {"value": 12.5, "unit": "W"})

    def test_telemetry_metrics_preserve_units_and_nvml_conversions(self):
        handle = object()
        fake_pynvml = SimpleNamespace(
            NVML_TEMPERATURE_GPU=0,
            NVML_CLOCK_GRAPHICS=0,
            NVML_CLOCK_SM=1,
            NVML_CLOCK_MEM=2,
            NVML_CLOCK_VIDEO=3,
        )
        responses = {
            "nvmlDeviceGetTemperature": 36,
            "nvmlDeviceGetUtilizationRates": SimpleNamespace(gpu=25, memory=40),
            "nvmlDeviceGetClockInfo": 210,
            "nvmlDeviceGetPowerUsage": 5808,
            "nvmlDeviceGetTotalEnergyConsumption": 1234000,
            "nvmlDeviceGetPerformanceState": 8,
            "nvmlDeviceGetCurrPcieLinkGeneration": 1,
            "nvmlDeviceGetCurrPcieLinkWidth": 16,
        }

        def query(_handle, name, *args):
            return responses.get(name)

        with patch.object(gpu, "pynvml", fake_pynvml), \
             patch.object(gpu._NVML, "device", return_value=(handle, {"pci_bus_id": "0000:01:00.0"})), \
             patch.object(gpu._NVML, "query", side_effect=query), \
             patch.object(gpu._NVML, "encoder_decoder_utilization", side_effect=[70, 20]), \
             patch.object(gpu._NVML, "throttle_reasons", return_value=["GPU Idle"]):
            metrics = self.collector.telemetry_metrics()

        self.assertEqual(metrics["gpu.temperature_c"].value, 36)
        self.assertEqual(metrics["gpu.utilization_pct"].value, 25)
        self.assertEqual(metrics["gpu.memory_utilization_pct"].value, 40)
        self.assertEqual(metrics["gpu.core_clock_mhz"].value, 210)
        self.assertEqual(metrics["gpu.power_w"].value, 5.808)
        self.assertEqual(metrics["gpu.energy_j"].value, 1234.0)
        self.assertEqual(metrics["gpu.encoder_utilization_pct"].value, 70)
        self.assertEqual(metrics["gpu.decoder_utilization_pct"].value, 20)
        self.assertEqual(metrics["gpu.throttle_reasons"].value, ["GPU Idle"])

    def test_throttle_reasons_use_event_api_and_return_human_readable_labels(self):
        handle = object()
        fake_pynvml = SimpleNamespace(
            nvmlClocksEventReasonGpuIdle=0x1,
            nvmlClocksEventReasonApplicationsClocksSetting=0x2,
            nvmlClocksEventReasonSwPowerCap=0x4,
            nvmlClocksEventReasonHwSlowdown=0x8,
            nvmlClocksEventReasonSyncBoost=0x10,
            nvmlClocksEventReasonSwThermalSlowdown=0x20,
            nvmlClocksEventReasonHwThermalSlowdown=0x40,
            nvmlClocksEventReasonHwPowerBrakeSlowdown=0x80,
            nvmlClocksEventReasonDisplayClockSetting=0x100,
            nvmlClocksThrottleReasonBoardLimit=0x200,
            nvmlClocksThrottleReasonReliability=0x400,
            nvmlClocksThrottleReasonAll=0x7fffffff,
        )
        with patch.object(gpu, "pynvml", fake_pynvml), \
             patch.object(gpu._NVML, "query", return_value=0x1):
            self.assertEqual(gpu._NVML.throttle_reasons(handle), ["GPU Idle"])
        with patch.object(gpu, "pynvml", fake_pynvml), \
             patch.object(gpu._NVML, "query", return_value=0):
            self.assertEqual(gpu._NVML.throttle_reasons(handle), ["None"])

    def test_throttle_reasons_preserve_unknown_bits_without_generic_all_flag(self):
        handle = object()
        fake_pynvml = SimpleNamespace(nvmlClocksEventReasonGpuIdle=0x1)
        with patch.object(gpu, "pynvml", fake_pynvml), \
             patch.object(gpu._NVML, "query", return_value=0x5):
            self.assertEqual(gpu._NVML.throttle_reasons(handle), ["GPU Idle", "Unknown (0x4)"])

    def test_memory_fan_metrics_keep_reserved_memory_separate(self):
        handle = object()
        with patch.object(gpu._NVML, "device", return_value=(handle, {})), \
             patch.object(gpu._NVML, "memory_info", return_value={
                 "total": 12 * gpu.MIB, "used": 2 * gpu.MIB,
                 "free": 9 * gpu.MIB, "reserved": gpu.MIB,
             }), \
             patch.object(gpu._NVML, "query", side_effect=lambda _h, name, *args: {
                 "nvmlDeviceGetEnforcedPowerLimit": 200000,
                 "nvmlDeviceGetFanSpeed": 0,
             }.get(name)), \
             patch.object(gpu._NVML, "fan_speed_rpm", return_value=0):
            metrics = self.collector.memory_fan_metrics()

        self.assertEqual(metrics["gpu.vram_used_mib"].value, 2.0)
        self.assertEqual(metrics["gpu.vram_reserved_mib"].value, 1.0)
        self.assertEqual(metrics["gpu.vram_free_mib"].value, 9.0)
        self.assertEqual(metrics["gpu.power_limit_w"].value, 200.0)
        self.assertEqual(metrics["gpu.fan_speed_rpm"].value, 0)

    def test_sensor_metrics_use_nvapi_and_report_status(self):
        handle = object()
        readings = {
            "hotspot_temp_c": 58.0,
            "memory_temp_c": 46.0,
            "core_voltage_v": 0.925,
            "memory_chip_temps_c": [45.0, 46.0, 44.0, None, None, None],
            "status": {
                "nvapi_available": True, "thermal_available": True, "voltage_available": True,
                "core_temperature_available": True, "core_temperature_c": 37.0,
                "hotspot_temperature_available": True, "memory_temperature_available": True,
                "memory_chip_0_available": True, "memory_chip_1_available": True,
            },
        }
        with patch.object(gpu._NVML, "device", return_value=(handle, {"pci_bus_id": "0000:01:00.0"})), \
             patch.object(gpu._NVAPI, "read", return_value=readings):
            metrics = self.collector.sensor_metrics()
        self.assertEqual(metrics["gpu.hotspot_temperature_c"].value, 58.0)
        self.assertEqual(metrics["gpu.memory_temperature_c"].value, 46.0)
        self.assertEqual(metrics["gpu.voltage_v"].value, 0.925)
        self.assertEqual(metrics["gpu.memory_chip_0_temperature_c"].value, 45.0)
        self.assertEqual(metrics["gpu.memory_chip_1_temperature_c"].value, 46.0)
        self.assertEqual(metrics["gpu.memory_temperature_c"].value, 46.0)
        self.assertTrue(metrics["gpu.sensor_status.nvapi_available"].value)
        self.assertEqual(metrics["gpu.sensor_status.core_temperature_c"].value, 37.0)
        self.assertEqual(metrics["gpu.sensor_status.hwmon_sensor_count"].value, 0)
        self.assertEqual(metrics["gpu.sensors"].value, {})


    def test_identity_metrics_preserve_inventory_and_power_limit_units(self):
        handle = object()
        info = {
            "name": "NVIDIA GeForce RTX 4070",
            "uuid": "GPU-test",
            "pci_bus_id": "0000:01:00.0",
        }
        responses = {
            "nvmlDeviceGetVbiosVersion": b"95.04.3e.08.2a",
            "nvmlSystemGetDriverVersion": b"620.85.02",
            "nvmlDeviceGetPowerManagementDefaultLimit": 200000,
        }
        with patch.object(gpu._NVML, "device", return_value=(handle, info)), \
             patch.object(gpu._NVML, "memory_info", return_value={
                 "total": 12 * gpu.MIB, "used": gpu.MIB,
                 "free": 10 * gpu.MIB, "reserved": gpu.MIB,
             }), \
             patch.object(gpu._NVML, "query", side_effect=lambda _h, name, *args: responses.get(name)), \
             patch.object(gpu._NVML, "call", side_effect=lambda name, *args: responses.get(name)), \
             patch.object(gpu._NVML, "power_limit_constraints", return_value=(100000, 250000)), \
             patch.object(gpu._NVML, "architecture_name", return_value="Ada"):
            metrics = self.collector.identity_metrics()

        self.assertEqual(metrics["gpu.name"].value, info["name"])
        self.assertEqual(metrics["gpu.vram_total_mib"].value, 12.0)
        self.assertEqual(metrics["gpu.power_limit_min_w"].value, 100.0)
        self.assertEqual(metrics["gpu.power_limit_max_w"].value, 250.0)
        self.assertEqual(metrics["gpu.power_limit_default_w"].value, 200.0)
        self.assertIn("gpu.pcie.generation_gpu_max", metrics)
        self.assertIsNone(metrics["gpu.pcie.generation_gpu_max"].value)
        self.assertEqual(metrics["gpu.pcie.bus_id"].value, "0000:01:00.0")

    def test_all_v27_metric_ids_are_present_across_the_five_jobs(self):
        with patch.object(gpu._NVML, "device", return_value=None), \
             patch.object(gpu._NVAPI, "read", return_value={
                 "hotspot_temp_c": None, "memory_temp_c": None,
                 "core_voltage_v": None, "status": {},
             }):
            groups = [
                self.collector.identity_metrics(),
                self.collector.telemetry_metrics(),
                self.collector.memory_fan_metrics(),
                self.collector.sensor_metrics(),
                self.collector.pcie_throughput_metrics(),
            ]
        names = {name for group in groups for name in group}
        self.assertGreater(len(names), 39)
        self.assertTrue({
            "gpu.temperature_c", "gpu.hotspot_temperature_c", "gpu.memory_temperature_c",
            "gpu.memory_chip_0_temperature_c", "gpu.memory_chip_5_temperature_c",
            "gpu.voltage_v", "gpu.vram_reserved_mib", "gpu.energy_j",
            "gpu.pcie_rx_kb_s", "gpu.pcie_tx_kb_s", "gpu.sensor_status.nvapi_available",
            "gpu.sensor_status.memory_chip_5_available", "gpu.power_limit_min_w",
            "gpu.pcie.bus_id", "gpu.pcie.upstream_bridge.bus_id",
        }.issubset(names))
        self.assertNotIn("gpu.sensor_status", names)
        self.assertNotIn("gpu.pcie", names)

    def test_pcie_throughput_is_an_independent_metric_group(self):
        handle = object()
        with patch.object(gpu._NVML, "device", return_value=(handle, {})), \
             patch.object(gpu._NVML, "pcie_throughput", return_value=(123, 45)):
            metrics = self.collector.pcie_throughput_metrics()
        self.assertEqual(metrics["gpu.pcie_rx_kb_s"].value, 123)
        self.assertEqual(metrics["gpu.pcie_tx_kb_s"].value, 45)

    def test_missing_gpu_returns_null_dynamic_metrics(self):
        with patch.object(gpu._NVML, "device", return_value=None):
            metrics = self.collector.telemetry_metrics()
        self.assertIn("gpu.temperature_c", metrics)
        self.assertIsNone(metrics["gpu.temperature_c"].value)
        self.assertIsNone(metrics["gpu.throttle_reasons"].value)


if __name__ == "__main__":
    unittest.main()
