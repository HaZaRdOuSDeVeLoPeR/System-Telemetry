import unittest
from unittest.mock import patch

import collectors.graphics as graphics
from core.models import Metric


class GraphicsCollectorTests(unittest.TestCase):
    def test_vulkan_version_decode(self):
        raw = (1 << 22) | (3 << 12) | 280
        self.assertEqual(graphics._version_string(raw), "1.3.280")

    def test_vaapi_profile_parser(self):
        result = graphics._parse_vaapi(
            "Driver version: Mesa Gallium driver 25.0\n"
            "VAProfileH264Main : VAEntrypointVLD\n"
            "VAProfileHEVCMain : VAEntrypointEncSlice"
        )
        self.assertTrue(result["available"])
        self.assertEqual(result["driver"], "Mesa Gallium driver 25.0")
        self.assertEqual(result["profiles"], [
            {"profile": "H264Main", "entrypoint": "VLD"},
            {"profile": "HEVCMain", "entrypoint": "EncSlice"},
        ])

    def test_ffmpeg_encoder_decoder_parser(self):
        output = """
 V..... h264_nvenc           NVIDIA NVENC H.264 encoder
 V..... hevc_nvenc           NVIDIA NVENC hevc encoder
 V..... h264                 H.264 decoder
"""
        self.assertEqual(graphics._parse_ffmpeg_list(output), ["h264_nvenc", "hevc_nvenc", "h264"])

    def test_pci_bus_id_normalization_matches_eight_digit_nvml_domains(self):
        self.assertEqual(graphics._normalize_pci_bus_id("00000000:01:00.0"), "0000:01:00.0")
        self.assertEqual(graphics._normalize_pci_bus_id(b"0000:01:00.0\x00"), "0000:01:00.0")

    def test_target_gpu_can_be_configured_without_nvml(self):
        self.assertEqual(graphics._target_gpu_pci({"gpu_pci_bus_id": "0000:01:00.0"}), "0000:01:00.0")

    def test_registered_collector_returns_expected_metric_groups(self):
        with (
            patch.object(graphics, "_target_gpu_pci", return_value="0000:01:00.0"),
            patch.object(graphics, "_vulkan_version", return_value={"available": True}),
            patch.object(graphics, "_opengl_version", return_value={"available": True}),
            patch.object(graphics, "_opencl_versions", return_value={"available": True}),
            patch.object(graphics, "_video_capabilities", return_value={
                "graphics.video.vaapi": Metric({"available": True}, "json", "vainfo"),
                "graphics.video.ffmpeg": Metric({"available": True}, "json", "ffmpeg"),
            }),
        ):
            result = graphics.collect_graphics({})
        self.assertEqual(set(result), {
            "graphics.vulkan", "graphics.opengl", "graphics.opencl",
            "graphics.video.vaapi", "graphics.video.ffmpeg", "graphics.collection_timings_ms",
        })
        self.assertEqual(result["graphics.opengl"].source, "egl+opengl")
        self.assertEqual(result["graphics.video.ffmpeg"].source, "ffmpeg")


if __name__ == "__main__":
    unittest.main()
