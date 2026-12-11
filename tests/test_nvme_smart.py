import ctypes
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sys
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from collectors.disk import (
    IOCTL_NVME_ADMIN_CMD, SMART_LOG_SIZE, build_admin_command,
    parse_smart_log, read_controller_smart,
)


class NvmeSmartTests(unittest.TestCase):
    def test_admin_command_layout(self):
        command = build_admin_command(0x1122334455667788)
        self.assertEqual(len(command), 72)
        self.assertEqual(command[0], 0x02)
        self.assertEqual(struct.unpack_from("<I", command, 4)[0], 0xFFFFFFFF)
        self.assertEqual(struct.unpack_from("<Q", command, 24)[0], 0x1122334455667788)
        self.assertEqual(struct.unpack_from("<I", command, 40)[0], 0x007F0002)

    def test_parse_smart_log_and_data_unit_conversion(self):
        data = bytearray(SMART_LOG_SIZE)
        data[0] = 0
        struct.pack_into("<H", data, 1, 321)
        data[3:6] = bytes((100, 5, 4))
        data[32:48] = (82_524_996).to_bytes(16, "little")
        data[48:64] = (69_777_403).to_bytes(16, "little")
        data[64:80] = (123456).to_bytes(16, "little")
        data[80:96] = (654321).to_bytes(16, "little")
        parsed = parse_smart_log(bytes(data))
        self.assertEqual(parsed["data_units_read"], 82_524_996)
        self.assertEqual(parsed["data_units_written"], 69_777_403)
        self.assertAlmostEqual(parsed["temperature_c"], 47.85, places=2)
        self.assertEqual(parsed["data_read_bytes"], 82_524_996 * 512_000)
        self.assertEqual(parsed["percentage_used"], 4)

    def test_rejects_truncated_log(self):
        with self.assertRaises(ValueError):
            parse_smart_log(b"short")

    def test_read_controller_uses_read_only_admin_ioctl(self):
        with tempfile.TemporaryDirectory() as tmp:
            dev = Path(tmp) / "nvme0"
            dev.touch()
            expected = bytearray(SMART_LOG_SIZE)
            struct.pack_into("<H", expected, 1, 321)
            expected[32:48] = (9).to_bytes(16, "little")

            def fake_ioctl(fd, request, command, mutate):
                self.assertEqual(request, IOCTL_NVME_ADMIN_CMD)
                self.assertTrue(mutate)
                address = struct.unpack_from("<Q", command, 24)[0]
                ctypes.memmove(address, bytes(expected), len(expected))
                struct.pack_into("<I", command, 68, 0)
                return 0

            result = read_controller_smart("nvme0", Path(tmp), fake_ioctl)
            self.assertEqual(result["data_units_read"], 9)
            self.assertAlmostEqual(result["temperature_c"], 47.85, places=2)



if __name__ == "__main__":
    unittest.main()
