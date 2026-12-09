from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from collectors import memory
from telemetry import commit_job


class MemoryParserTests(unittest.TestCase):
    def test_meminfo_parser_converts_kib_to_bytes_and_skips_bad_lines(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'meminfo'
            path.write_text('MemTotal:  1024 kB\nMalformed line\nBad: nope kB\nHuge: 7\n')
            self.assertEqual(memory._read_meminfo(path), {'MemTotal': 1024 * 1024, 'Huge': 7})

    def test_pressure_parser_reads_some_and_full(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'memory'
            path.write_text(
                'some avg10=1.25 avg60=0.50 avg300=0.10 total=12345\n'
                'full avg10=0.25 avg60=0.10 avg300=0.01 total=456\n'
            )
            self.assertEqual(memory._read_pressure(path), {
                'some': {'avg10': 1.25, 'avg60': 0.5, 'avg300': 0.1, 'total': 12345},
                'full': {'avg10': 0.25, 'avg60': 0.1, 'avg300': 0.01, 'total': 456},
            })

    def test_zram_mm_stat_maps_kernel_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            device = Path(directory) / 'zram0'
            device.mkdir()
            (device / 'disksize').write_text(str(8 * 1024**3))
            (device / 'mm_stat').write_text('1048576 524288 600000 0 700000 2 3 4 5')
            result = memory._read_zram_device(device)
            self.assertEqual(result['disksize'], 8 * 1024**3)
            self.assertEqual(result['original'], 1048576)
            self.assertEqual(result['compressed'], 524288)
            self.assertEqual(result['memory_used'], 600000)
            self.assertEqual(result['memory_limit'], 0)


class MemoryCollectionTests(unittest.TestCase):
    def setUp(self):
        self.meminfo = {
            'MemTotal': 8 * 1024**3,
            'MemAvailable': 3 * 1024**3,
            'MemFree': 2 * 1024**3,
            'Cached': 1 * 1024**3,
            'Buffers': 128 * 1024**2,
            'Shmem': 64 * 1024**2,
            'Slab': 256 * 1024**2,
            'SReclaimable': 192 * 1024**2,
            'SUnreclaim': 64 * 1024**2,
            'Active': 2 * 1024**3,
            'Inactive': 1 * 1024**3,
            'Dirty': 16 * 1024**2,
            'Writeback': 8 * 1024**2,
            'SwapTotal': 2 * 1024**3,
            'SwapFree': 512 * 1024**2,
        }

    def test_configured_ram_temperature_reads_exact_lm_sensors_identifier(self):
        sensor_id = 'spd5118-i2c-6-50.temp1.temp1_input'
        snapshot = {
            'spd5118-i2c-6-50': {
                'Adapter': 'SMBus PIIX4 adapter port 0 at 0b00',
                'temp1': {'temp1_input': 41.0},
            }
        }
        with patch.object(memory, '_read_meminfo', return_value=self.meminfo), \
             patch.object(memory, '_read_pressure', side_effect=OSError), \
             patch.object(memory, '_collect_zram', return_value={}), \
             patch.object(memory, 'read_sensor_snapshot', return_value=snapshot):
            result = memory.collect_dynamic({
                'timeout_ms': 500,
                'memory_sensors': {'temperature': sensor_id},
            })
        self.assertEqual(result['memory.ram.temperature_c']['value'], 41.0)
        status = result['memory.sensor_status']['value']['temperature']
        self.assertEqual(status['sensor'], sensor_id)
        self.assertTrue(status['available'])
        self.assertIsNone(status['error'])

    def test_configured_ram_temperature_reports_missing_sensor(self):
        sensor_id = 'missing-chip.temp1.temp1_input'
        snapshot = {'other-chip': {'temp1': {'temp1_input': 38.0}}}
        with patch.object(memory, '_read_meminfo', return_value=self.meminfo), \
             patch.object(memory, '_read_pressure', side_effect=OSError), \
             patch.object(memory, '_collect_zram', return_value={}), \
             patch.object(memory, 'read_sensor_snapshot', return_value=snapshot):
            result = memory.collect_dynamic({
                'timeout_ms': 500,
                'memory_sensors': {'temperature': sensor_id},
            })
        self.assertIsNone(result['memory.ram.temperature_c']['value'])
        status = result['memory.sensor_status']['value']['temperature']
        self.assertFalse(status['available'])
        self.assertIn('not present', status['error'])

    def test_unconfigured_ram_temperature_does_not_query_lm_sensors(self):
        with patch.object(memory, '_read_meminfo', return_value=self.meminfo), \
             patch.object(memory, '_read_pressure', side_effect=OSError), \
             patch.object(memory, '_collect_zram', return_value={}), \
             patch.object(memory, 'read_sensor_snapshot') as read_sensors:
            result = memory.collect_dynamic({})
        self.assertNotIn('memory.ram.temperature_c', result)
        self.assertNotIn('memory.sensor_status', result)
        read_sensors.assert_not_called()

    def test_static_collection_reports_only_ram_capacity(self):
        with patch.object(memory, '_read_meminfo', return_value=self.meminfo):
            result = memory.collect_static({})
        self.assertEqual(result, {'memory.ram.total_mib': {'value': 8192.0, 'unit': 'MiB'}})

    def test_dynamic_collection_reports_ram_swap_psi_and_zram(self):
        pressure = {
            'some': {'avg10': 1.0, 'avg60': 0.5, 'avg300': 0.1, 'total': 1000},
            'full': {'avg10': 0.2, 'avg60': 0.1, 'avg300': 0.01, 'total': 200},
        }
        zram = {
            'zram0': {
                'disksize': 8 * 1024**3,
                'memory_limit': 0,
                'original': 1024 * 1024**2,
                'compressed': 512 * 1024**2,
                'memory_used': 600 * 1024**2,
            }
        }
        with patch.object(memory, '_read_meminfo', return_value=self.meminfo), \
             patch.object(memory, '_read_pressure', return_value=pressure), \
             patch.object(memory, '_collect_zram', return_value=zram):
            result = memory.collect_dynamic({})

        self.assertEqual(result['memory.ram.used_mib']['value'], 5120.0)
        self.assertEqual(result['memory.ram.available_mib']['value'], 3072.0)
        self.assertEqual(result['memory.ram.utilization_pct']['value'], 62.5)
        self.assertEqual(result['memory.swap.total_mib']['value'], 2048.0)
        self.assertEqual(result['memory.swap.used_mib']['value'], 1536.0)
        self.assertEqual(result['memory.swap.free_mib']['value'], 512.0)
        self.assertEqual(result['memory.swap.utilization_pct']['value'], 75.0)
        self.assertEqual(result['memory.pressure.some_avg10_pct']['value'], 1.0)
        self.assertEqual(result['memory.pressure.full_total_us']['value'], 200)
        self.assertEqual(result['memory.zram.zram0.disksize_mib']['value'], 8192.0)
        self.assertEqual(result['memory.zram.zram0.compression_ratio']['value'], 2.0)
        self.assertEqual(result['memory.zram.zram0.memory_efficiency_pct']['value'], 170.7)

    def test_zero_swap_capacity_has_zero_usage_and_null_utilization(self):
        meminfo = dict(self.meminfo, SwapTotal=0, SwapFree=0)
        with patch.object(memory, '_read_meminfo', return_value=meminfo), \
             patch.object(memory, '_read_pressure', side_effect=OSError), \
             patch.object(memory, '_collect_zram', return_value={}):
            result = memory.collect_dynamic({})
        self.assertEqual(result['memory.swap.used_mib']['value'], 0.0)
        self.assertEqual(result['memory.swap.free_mib']['value'], 0.0)
        self.assertIsNone(result['memory.swap.utilization_pct']['value'])

    def test_dynamic_registry_accepts_declared_zram_metrics_and_rejects_unknown_ids(self):
        cache = {'metrics': {}}
        result = {
            'memory.ram.used_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.available_mib': {'value': 2.0, 'unit': 'MiB'},
            'memory.ram.utilization_pct': {'value': 33.3, 'unit': '%'},
            'memory.ram.free_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.cached_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.buffers_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.shared_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.slab_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.slab_reclaimable_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.slab_unreclaimable_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.active_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.inactive_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.dirty_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.writeback_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.swap.total_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.swap.used_mib': {'value': 0.0, 'unit': 'MiB'},
            'memory.swap.free_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.swap.utilization_pct': {'value': 0.0, 'unit': '%'},
            'memory.zram.zram0.compression_ratio': {'value': 2.0, 'unit': 'ratio'},
        }
        commit_job(cache, 'memory_dynamic', 'memory.collect_dynamic', result, 1, 2, 5000)
        self.assertEqual(cache['metrics']['memory.zram.zram0.compression_ratio']['value'], 2.0)
        result['memory.zram.zram0.unexpected_metric'] = {'value': 1, 'unit': 'MiB'}
        with self.assertRaisesRegex(ValueError, 'unregistered metric ID'):
            commit_job(cache, 'memory_dynamic', 'memory.collect_dynamic', result, 2, 3, 5000)

    def test_failed_dynamic_collection_retains_optional_metrics_as_stale(self):
        cache = {'metrics': {
            'memory.zram.zram0.compression_ratio': {
                'value': 2.0, 'unit': 'ratio', 'source': 'memory_dynamic', 'stale': False
            }
        }}
        from telemetry import fail_job
        fail_job(cache, 'memory_dynamic', 'memory.collect_dynamic', 'read failed', 123.0)
        record = cache['metrics']['memory.zram.zram0.compression_ratio']
        self.assertEqual(record['value'], 2.0)
        self.assertTrue(record['stale'])
        self.assertEqual(record['error'], 'read failed')

    def test_successful_collection_removes_legacy_memory_metric_ids(self):
        cache = {'metrics': {
            'memory.ram_used_mib': {'value': 1.0, 'source': 'memory_dynamic'},
            'memory.swap_total_mib': {'value': 2.0, 'source': 'memory_static'},
        }}
        dynamic = {
            'memory.ram.used_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.available_mib': {'value': 2.0, 'unit': 'MiB'},
            'memory.ram.utilization_pct': {'value': 33.3, 'unit': '%'},
            'memory.ram.free_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.cached_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.buffers_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.shared_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.slab_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.slab_reclaimable_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.slab_unreclaimable_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.active_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.inactive_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.dirty_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.writeback_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.swap.total_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.swap.used_mib': {'value': 0.0, 'unit': 'MiB'},
            'memory.swap.free_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.swap.utilization_pct': {'value': 0.0, 'unit': '%'},
        }
        commit_job(cache, 'memory_dynamic', 'memory.collect_dynamic', dynamic, 1, 2, 5000)
        self.assertNotIn('memory.ram_used_mib', cache['metrics'])
        self.assertNotIn('memory.ram_available_mib', cache['metrics'])
        self.assertNotIn('memory.swap_used_mib', cache['metrics'])
        self.assertIn('memory.swap_total_mib', cache['metrics'])

        commit_job(
            cache, 'memory_static', 'memory.collect_static',
            {'memory.ram.total_mib': {'value': 8192.0, 'unit': 'MiB'}}, 1, 2, 600000
        )
        self.assertNotIn('memory.ram_total_mib', cache['metrics'])
        self.assertNotIn('memory.swap_total_mib', cache['metrics'])

    def test_disappeared_dynamic_device_metrics_are_removed_after_success(self):
        cache = {'metrics': {
            'memory.zram.zram0.compression_ratio': {
                'value': 2.0, 'unit': 'ratio', 'source': 'memory_dynamic'
            }
        }}
        result = {
            'memory.ram.used_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.available_mib': {'value': 2.0, 'unit': 'MiB'},
            'memory.ram.utilization_pct': {'value': 33.3, 'unit': '%'},
            'memory.ram.free_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.cached_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.buffers_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.shared_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.slab_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.slab_reclaimable_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.slab_unreclaimable_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.active_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.inactive_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.dirty_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.ram.writeback_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.swap.total_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.swap.used_mib': {'value': 0.0, 'unit': 'MiB'},
            'memory.swap.free_mib': {'value': 1.0, 'unit': 'MiB'},
            'memory.swap.utilization_pct': {'value': 0.0, 'unit': '%'},
        }
        commit_job(cache, 'memory_dynamic', 'memory.collect_dynamic', result, 1, 2, 5000)
        self.assertNotIn('memory.zram.zram0.compression_ratio', cache['metrics'])


if __name__ == '__main__':
    unittest.main()
