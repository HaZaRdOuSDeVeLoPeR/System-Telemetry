import sys
import tempfile
import unittest
from typing import Any
from pathlib import Path

from collectors import memory as MODULE

class MemoryCollectorTests(unittest.TestCase):
    def test_meminfo_values_are_normalized_to_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "meminfo"
            path.write_text("MemTotal:       32768000 kB\nHugePages_Total: 4\nBad: nope kB\n")
            values = MODULE.parse_meminfo(path)
            self.assertEqual(values["MemTotal"], 32768000 * 1024)
            self.assertEqual(values["HugePages_Total"], 4)
            self.assertNotIn("Bad", values)

    def test_spd_device_discovery_is_cached_and_refreshes_after_ttl(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bus = root / "bus/i2c/devices"
            first = bus / "6-0050"
            first.mkdir(parents=True)
            (first / "eeprom").write_bytes(bytes(1024))
            (first / "name").write_text("spd5118")
            collector = MODULE.MemoryCollector(root, root / "proc")
            second = bus / "6-0052"

            try:
                with patch("core.discovery.time.monotonic", side_effect=[0.0, 1.0, 31.0]):
                    initial = collector.discover_spd_devices()
                    second.mkdir()
                    (second / "eeprom").write_bytes(bytes(1024))
                    (second / "name").write_text("spd5118")
                    cached = collector.discover_spd_devices()
                    refreshed = collector.discover_spd_devices()

                self.assertEqual(initial, [first])
                self.assertEqual(cached, [first])
                self.assertEqual(refreshed, [first, second])
            finally:
                collector.close()

    def test_psi_parser_emits_scope_tagged_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "memory"
            path.write_text("some avg10=0.12 avg60=0.05 avg300=0.01 total=1234\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=12\n")
            records = MODULE.parse_psi(path)
            self.assertEqual(len(records), 2)
            self.assertEqual(records[0][2], {"scope": "some"})
            self.assertAlmostEqual(records[0][1]["avg10"], 0.12)
            self.assertEqual(records[0][1]["total_us"], 1234)

    def test_ddr5_spd_identity_capacity_and_crc(self):
        raw = bytearray(1024)
        raw[2] = 0x12
        raw[3] = 0x02
        raw[4] = 4  # 16-Gbit die
        raw[6] = 1 << 5  # x8 device width
        raw[7] = 3 << 5  # 8 bank groups
        raw[234] = 0  # one rank
        raw[235] = (1 << 5) | 2  # two subchannels, 32-bit channel bus
        raw[521:551] = b"CMK32GX5M2B6000C40".ljust(30, b" ")
        crc = MODULE.crc16_jedec(bytes(raw[:510]))
        raw[510:512] = crc.to_bytes(2, "little")
        decoded: Any = MODULE.decode_ddr5_spd(bytes(raw), "6-0050")
        self.assertEqual(decoded["dram_type"], "DDR5")
        self.assertEqual(decoded["module_type"], "UDIMM")
        self.assertEqual(decoded["capacity_gib"], 16)
        self.assertEqual(decoded["ranks"], 1)
        self.assertTrue(decoded["crc_valid"])
        self.assertEqual(decoded["part_number"], "CMK32GX5M2B6000C40")

    def test_spd_rejects_unknown_or_short_payload(self):
        self.assertIsNone(MODULE.decode_ddr5_spd(bytes(128), "slot"))
        raw = bytearray(512)
        raw[2] = 0x0C
        self.assertIsNone(MODULE.decode_ddr5_spd(bytes(raw), "slot"))

    def test_raphael_umc_decoder_reads_primary_and_secondary_timings(self):
        regs = {}
        base = 0
        regs[base | 0x50DF0] = 0
        regs[base | 0x50000] = 1
        regs[base | 0x50004] = 0
        regs[base | 0x50008] = 0
        regs[base | 0x5000C] = 0
        regs[base | 0x50100] = 0x80000701
        regs[base | 0x50D6C] = 0
        regs[base | 0x50200] = 0x000507D0  # 2000 MHz MCLK
        regs[base | 0x50204] = 0x22224024
        regs[base | 0x50208] = 0x00220062
        regs[base | 0x5020C] = 0x0F000A08
        regs[base | 0x50210] = 0x20
        regs[base | 0x50214] = 0x00140522
        regs[base | 0x50218] = 0x3C
        regs[base | 0x50220] = 0x03010A0A
        regs[base | 0x50224] = 0x0D010809
        regs[base | 0x50228] = 0x00000F08
        regs[base | 0x50230] = 0x00C01E61
        regs[base | 0x50234] = 0x20202A2A
        regs[base | 0x50250] = 0x00070000
        regs[base | 0x50254] = 0x0F0D0600
        regs[base | 0x50258] = 0x06102412
        regs[base | 0x5012C] = 0
        regs[base | 0x500D0] = 0
        regs[base | 0x500D4] = 0
        regs[base | 0x50260] = 0x01B70332
        regs[base | 0x502C0] = 0x003C017B

        def read(address):
            if address not in regs:
                raise OSError("register not available")
            return regs[address]

        records = MODULE.read_raphael_umc(read)
        self.assertEqual(len(records), 1)
        measurement, fields, tags = records[0]
        self.assertEqual(measurement, "memory_controller")
        self.assertEqual(tags, {"channel": "0"})
        self.assertEqual(fields["mclk_mhz"], 2000.0)
        self.assertEqual(fields["data_rate_mts"], 4000)
        self.assertEqual((fields["tcl"], fields["trcd_rd"], fields["trp"], fields["tras"], fields["trc"]), (36, 34, 34, 64, 98))
        self.assertEqual(fields["trfc1"], 818)
        self.assertEqual(fields["trfc2"], 439)

    def test_perf_format_encodes_event_and_direction_from_sysfs_layout(self):
        config, config1, config2 = MODULE.encode_perf_event(
            {"event": "config:0-7", "rdwrmask": "config:8-9"}, 0x0A, 0x02
        )
        self.assertEqual(config, 0x20A)
        self.assertEqual((config1, config2), (0, 0))

    def test_perf_format_supports_noncontiguous_and_config1_fields(self):
        config, config1, config2 = MODULE.encode_perf_event(
            {"event": "config:0-3,8-11", "rdwrmask": "config1:4-5"}, 0xA5, 0x02
        )
        self.assertEqual(config, 0x0A05)
        self.assertEqual(config1, 0x20)
        self.assertEqual(config2, 0)

    def test_perf_bandwidth_uses_counter_delta_and_multiplex_scaling(self):
        previous = (100, 1_000_000_000, 1_000_000_000)
        current = (1_000_100, 2_000_000_000, 2_000_000_000)
        test_bandwidth: Any = MODULE.calculate_counter_bandwidth(previous, current, 1.0)     
        self.assertAlmostEqual(test_bandwidth, 0.064)

        multiplexed_previous = (100, 1_000_000_000, 500_000_000)
        multiplexed = (1_000_100, 2_000_000_000, 750_000_000)
        test_bandwidth: Any = MODULE.calculate_counter_bandwidth(multiplexed_previous, multiplexed, 1.0)
        self.assertAlmostEqual(test_bandwidth, 0.256)
        self.assertIsNone(MODULE.calculate_counter_bandwidth(None, current, 1.0))

    def test_smu_transport_uses_separate_sysfs_write_and_read_opens(self):
        from unittest.mock import call, patch
        smn_attribute = Path("/sys/kernel/ryzen_smu_drv/smn")
        with patch.object(MODULE.os, "open", side_effect=[17, 18]) as open_mock, \
             patch.object(MODULE.os, "close") as close_mock, \
             patch.object(MODULE.os, "write", return_value=4) as write_mock, \
             patch.object(MODULE.os, "read", return_value=bytes.fromhex("78563412")) as read_mock:
            with MODULE.ReadOnlyRyzenSMU(smn_attribute) as smu:
                self.assertEqual(smu.read_smn(0x50204), 0x12345678)
            self.assertEqual(open_mock.call_args_list, [
                call(smn_attribute, MODULE.os.O_WRONLY | MODULE.os.O_CLOEXEC),
                call(smn_attribute, MODULE.os.O_RDONLY | MODULE.os.O_CLOEXEC),
            ])
            write_mock.assert_called_once_with(17, bytes.fromhex("04020500"))
            read_mock.assert_called_once_with(18, 4)
            self.assertEqual(close_mock.call_args_list, [call(17), call(18)])

    def test_smu_transport_rejects_short_sysfs_response(self):
        from unittest.mock import patch
        with patch.object(MODULE.os, "open", return_value=17), \
             patch.object(MODULE.os, "close"), \
             patch.object(MODULE.os, "lseek"), \
             patch.object(MODULE.os, "write", return_value=4), \
             patch.object(MODULE.os, "read", return_value=b"\x01\x02"):
            with MODULE.ReadOnlyRyzenSMU(Path("/sys/kernel/ryzen_smu_drv/smn")) as smu:
                with self.assertRaises(OSError):
                    smu.read_smn(0x50204)

    def test_umc_decoder_omits_channel_when_required_register_fails(self):
        def read(address):
            if address == 0x50DF0:
                return 0
            raise OSError("denied")
        self.assertEqual(MODULE.read_raphael_umc(read), [])

    def _write_pm_table_fixture(self, root: Path, *, include_table: bool = True) -> Path:
        driver = root / "kernel/ryzen_smu_drv"
        driver.mkdir(parents=True)
        (driver / "pm_table_version").write_bytes(MODULE.RAPHAEL_PM_TABLE_VERSION.to_bytes(4, "little"))
        (driver / "pm_table_size").write_bytes(MODULE.RAPHAEL_PM_TABLE_MIN_SIZE.to_bytes(8, "little"))
        if include_table:
            table = bytearray(MODULE.RAPHAEL_PM_TABLE_MIN_SIZE)
            values = {
                "vddcr_soc_v": (0x0D0, 1.25),
                "vddcr_misc_v": (0x0E4, 1.09),
                "fclk_mhz": (0x118, 2133.0),
                "uclk_mhz": (0x128, 3000.0),
                "mclk_mhz": (0x138, 3000.0),
                "cldo_vddp_v": (0x430, 1.10),
            }
            for offset, value in values.values():
                MODULE.struct.pack_into("<f", table, offset, value)
            (driver / "pm_table").write_bytes(table)
        return driver

    def test_pm_table_metadata_does_not_read_full_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            driver = self._write_pm_table_fixture(root, include_table=False)
            collector = MODULE.MemoryCollector(root, root / "proc")
            try:
                fields = collector.pm_table_fields({"pm_table_version", "pm_table_size_bytes"})
                self.assertEqual(fields, {
                    "pm_table_version": MODULE.RAPHAEL_PM_TABLE_VERSION,
                    "pm_table_size_bytes": MODULE.RAPHAEL_PM_TABLE_MIN_SIZE,
                })
                self.assertFalse((driver / "pm_table").exists())
            finally:
                collector.close()

    def test_pm_table_dynamic_job_returns_only_configured_clock_and_voltage_fields(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_pm_table_fixture(root)
            collector = MODULE.MemoryCollector(root, root / "proc")
            try:
                with patch.object(MODULE, "ReadOnlyRyzenSMU") as smu_mock:
                    records = collector.collect_metric({
                        "name": "memory_controller_clocks",
                        "source": "ryzen_smu-pm-table",
                        "fields": ["vddcr_soc_v", "fclk_mhz", "mclk_mhz"],
                    })
                smu_mock.assert_not_called()
                self.assertEqual(len(records), 1)
                measurement, fields, tags = records[0]
                self.assertEqual(measurement, "memory_controller_clocks")
                self.assertIsNone(tags)
                self.assertEqual(set(fields), {"vddcr_soc_v", "fclk_mhz", "mclk_mhz"})
                self.assertAlmostEqual(fields["vddcr_soc_v"], 1.25, places=5)
                self.assertAlmostEqual(fields["fclk_mhz"], 2133.0, places=3)
                self.assertAlmostEqual(fields["mclk_mhz"], 3000.0, places=3)
            finally:
                collector.close()

    def test_hourly_controller_job_keeps_full_umc_and_pm_table_snapshot(self):
        from unittest.mock import MagicMock, patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            driver = self._write_pm_table_fixture(root, include_table=True)
            (driver / "codename").write_text("20")
            (driver / "smn").touch()
            collector = MODULE.MemoryCollector(root, root / "proc")
            try:
                smu = MagicMock()
                with patch.object(MODULE, "ReadOnlyRyzenSMU") as smu_class, \
                     patch.object(MODULE, "read_raphael_umc", return_value=[("memory_controller", {"tcl": 30}, {"channel": "0"})]):
                    smu_class.return_value.__enter__.return_value = smu
                    records = collector.collect_metric({"name": "memory_controller", "source": "ryzen_smu"})
                smu_class.assert_called_once()
                self.assertEqual(records[0], ("memory_controller", {"tcl": 30}, {"channel": "0"}))
                self.assertEqual(records[1][0], "memory_controller_clocks")
                fields = records[1][1]
                self.assertEqual(fields["pm_table_version"], MODULE.RAPHAEL_PM_TABLE_VERSION)
                self.assertEqual(fields["pm_table_size_bytes"], MODULE.RAPHAEL_PM_TABLE_MIN_SIZE)
                self.assertEqual(fields["uclk_mhz"], 3000.0)
                self.assertEqual(fields["mclk_mhz"], 3000.0)
                self.assertEqual(fields["fclk_mhz"], 2133.0)
                self.assertAlmostEqual(fields["vddcr_soc_v"], 1.25, places=5)
                self.assertAlmostEqual(fields["vddcr_misc_v"], 1.09, places=5)
                self.assertAlmostEqual(fields["cldo_vddp_v"], 1.10, places=5)
                self.assertIsNone(records[1][2])
            finally:
                collector.close()

    def test_memory_usage_collection_exports_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = root / "proc"
            (proc / "pressure").mkdir(parents=True)
            (proc / "meminfo").write_text("MemTotal: 100 kB\nMemFree: 25 kB\nMemAvailable: 50 kB\n")
            collector = MODULE.MemoryCollector(root / "sys", proc)
            try:
                records = collector.collect_metric({
                    "name": "memory_usage", "fields": {"total_bytes": "MemTotal", "free_bytes": "MemFree", "available_bytes": "MemAvailable"}
                })
                self.assertEqual(records[0][1], {
                    "total_bytes": 102400,
                    "free_bytes": 25600,
                    "available_bytes": 51200,
                    "usage_bytes": 51200,
                })
            finally:
                collector.close()


if __name__ == "__main__":
    unittest.main()
