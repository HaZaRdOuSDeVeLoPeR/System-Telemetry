import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
	sys.path.insert(0, ROOT)

from collectors import cpu, gpu, memory, nvme, graphics, network, sensors

FUNCTIONS = {
    'cpu.collect_static': cpu.collect_static,
    'cpu.collect_dynamic': cpu.collect_dynamic,
    'gpu.collect_dynamic': gpu.collect_dynamic,
    'gpu.collect_static': gpu.collect_static,
    'graphics.collect_static': graphics.collect_static,
    'memory.collect_dynamic': memory.collect_dynamic,
    'memory.collect_static': memory.collect_static,
    'nvme.collect_dynamic': nvme.collect_dynamic,
    'nvme.collect_static': nvme.collect_static,
    'sensors.collect_readings': sensors.collect_readings,
    'network.collect_inventory': network.collect_inventory,
    'network.collect_counters': network.collect_counters,
    'network.collect_addressing': network.collect_addressing,
    'network.collect_wifi': network.collect_wifi,
    'network.collect_public_ip': network.collect_public_ip,
}


# Scheduling policy class for each registered collector. This is explicit
# metadata rather than inferred from job IDs or function names.
INTERVAL_CLASSES = {
    'cpu.collect_static': 'static',
    'cpu.collect_dynamic': 'dynamic',
    'gpu.collect_dynamic': 'dynamic',
    'gpu.collect_static': 'static',
    'graphics.collect_static': 'static',
    'memory.collect_dynamic': 'dynamic',
    'memory.collect_static': 'static',
    'nvme.collect_dynamic': 'dynamic',
    'nvme.collect_static': 'static',
    'network.collect_inventory': 'static',
    'network.collect_counters': 'dynamic',
    'network.collect_addressing': 'dynamic',
    'network.collect_wifi': 'dynamic',
    'network.collect_public_ip': 'static',
    'sensors.collect_readings': 'dynamic',
}

OUTPUTS = {
    'cpu.collect_static': {
        'cpu.name': 'text', 'cpu.vendor': 'text', 'cpu.architecture': 'text',
        'cpu.logical_cores': 'count', 'cpu.physical_cores': 'count', 'cpu.sockets': 'count',
        'cpu.family': 'text', 'cpu.model': 'text', 'cpu.stepping': 'text', 'cpu.microcode': 'text',
        'cpu.cache_l1_bytes': 'bytes', 'cpu.cache_l2_bytes': 'bytes', 'cpu.cache_l3_bytes': 'bytes',
        'cpu.frequency_min_mhz': 'MHz', 'cpu.frequency_max_mhz': 'MHz',
    },
    'cpu.collect_dynamic': {
        'cpu.utilization_pct': '%', 'cpu.frequency_mhz': 'MHz', 'cpu.sensor_status': 'json',
        'cpu.temperature_c': '°C', 'cpu.voltage_v': 'V', 'cpu.power_w': 'W',
    },
    'gpu.collect_dynamic': {
        'gpu.temperature_c': '°C', 'gpu.hotspot_temperature_c': '°C', 'gpu.memory_temperature_c': '°C',
        'gpu.utilization_pct': '%', 'gpu.vram_used_mib': 'MiB',
        'gpu.vram_reserved_mib': 'MiB', 'gpu.vram_free_mib': 'MiB',
        'gpu.core_clock_mhz': 'MHz', 'gpu.sm_clock_mhz': 'MHz',
        'gpu.memory_clock_mhz': 'MHz', 'gpu.video_clock_mhz': 'MHz',
        'gpu.power_w': 'W', 'gpu.energy_j': 'J', 'gpu.voltage_v': 'V',
        'gpu.memory_utilization_pct': '%', 'gpu.fan_speed_pct': '%',
        'gpu.performance_state': 'index', 'gpu.encoder_utilization_pct': '%',
        'gpu.decoder_utilization_pct': '%', 'gpu.fan_speed_rpm': 'RPM',
        'gpu.power_limit_w': 'W', 'gpu.pcie_rx_kb_s': 'kB/s',
        'gpu.pcie_tx_kb_s': 'kB/s', 'gpu.pcie_generation_current': 'generation',
        'gpu.pcie_width_current': 'lanes', 'gpu.throttle_reasons': 'json',
        'gpu.sensors': 'json', 'gpu.sensor_status': 'json',
    },
    'gpu.collect_static': {
        'gpu.name': 'text', 'gpu.uuid': 'text', 'gpu.pci_bus_id': 'text',
        'gpu.driver_version': 'text', 'gpu.architecture': 'text',
        'gpu.vbios_version': 'text', 'gpu.vram_total_mib': 'MiB',
        'gpu.power_limit_min_w': 'W', 'gpu.power_limit_max_w': 'W',
        'gpu.power_limit_default_w': 'W', 'gpu.pcie': 'json',
    },
    'memory.collect_dynamic': {
        'memory.ram.used_mib': 'MiB', 'memory.ram.available_mib': 'MiB',
        'memory.ram.utilization_pct': '%', 'memory.ram.free_mib': 'MiB',
        'memory.ram.cached_mib': 'MiB', 'memory.ram.buffers_mib': 'MiB',
        'memory.ram.shared_mib': 'MiB', 'memory.ram.slab_mib': 'MiB',
        'memory.ram.slab_reclaimable_mib': 'MiB', 'memory.ram.slab_unreclaimable_mib': 'MiB',
        'memory.ram.active_mib': 'MiB', 'memory.ram.inactive_mib': 'MiB',
        'memory.ram.dirty_mib': 'MiB', 'memory.ram.writeback_mib': 'MiB',
        'memory.ram.temperature_c': '°C', 'memory.sensor_status': 'json',
        'memory.swap.total_mib': 'MiB', 'memory.swap.used_mib': 'MiB',
        'memory.swap.free_mib': 'MiB', 'memory.swap.utilization_pct': '%',
    },
    'memory.collect_static': {'memory.ram.total_mib': 'MiB'},
    'nvme.collect_dynamic': {
        'disk.temperature_c': '°C',
        'disk.reads_since_boot_gib': 'GiB',
        'disk.writes_since_boot_gib': 'GiB',
    },
    'sensors.collect_readings': {'sensors.readings': 'json'},
    'nvme.collect_static': {
		"disk.model": 'text', "disk.capacity": 'GiB',
        'disk.endurance_used_pct': '%', 'disk.endurance_remaining_pct': '%',
        'disk.total_reads_tb': 'TB', 'disk.total_writes_tb': 'TB',
        'disk.available_spare_pct': '%', 'disk.spare_threshold_pct': '%',
        'disk.critical_warning': 'bitfield', 'disk.power_cycles': 'count',
        'disk.power_on_hours': 'hours', 'disk.unsafe_shutdowns': 'count',
        'disk.media_errors': 'count', 'disk.error_log_entries': 'count',
        'disk.controller_busy_minutes': 'minutes',
        'disk.warning_temperature_time_min': 'minutes',
        'disk.critical_temperature_time_min': 'minutes',
    },
    'graphics.collect_static': {
        'graphics.collection_timings_ms': 'json',
        'graphics.opencl': 'json', 'graphics.opengl': 'json', 'graphics.vulkan': 'json',
        'graphics.video.vaapi': 'json', 'graphics.video.ffmpeg': 'json',
    },
    'network.collect_inventory': {'network.interfaces': 'json'},
    'network.collect_counters': {'network.interface_counters': 'json'},
    'network.collect_addressing': {'network.addressing': 'json'},
    'network.collect_wifi': {'network.wifi': 'json'},
    'network.collect_public_ip': {'network.public_ipv4': 'text', 'network.public_ipv6': 'text'},
}


# These outputs are valid only when their corresponding optional sensor is
# explicitly configured. The collector omits unconfigured sensor metrics.
OPTIONAL_OUTPUTS = {
    'memory.collect_dynamic': {'memory.ram.temperature_c', 'memory.sensor_status'},
    'cpu.collect_dynamic': {
        'cpu.temperature_c', 'cpu.voltage_v', 'cpu.power_w',
    },
    'gpu.collect_dynamic': {
        'gpu.hotspot_temperature_c', 'gpu.sensor_status', 'gpu.voltage_v',
    },
}


# Memory PSI and zram outputs are optional and have runtime-dependent IDs.
# Keep the patterns narrow so collectors cannot publish arbitrary metrics.
DYNAMIC_OUTPUTS = {
    'memory.collect_dynamic': (
        (r'memory\.pressure\.(?:some|full)_avg(?:10|60|300)_pct', '%'),
        (r'memory\.pressure\.(?:some|full)_total_us', 'us'),
        (r'memory\.zram\.zram[0-9]+\.disksize_mib', 'MiB'),
        (r'memory\.zram\.zram[0-9]+\.memory_limit_mib', 'MiB'),
        (r'memory\.zram\.zram[0-9]+\.original_mib', 'MiB'),
        (r'memory\.zram\.zram[0-9]+\.compressed_mib', 'MiB'),
        (r'memory\.zram\.zram[0-9]+\.memory_used_mib', 'MiB'),
        (r'memory\.zram\.zram[0-9]+\.compression_ratio', 'ratio'),
        (r'memory\.zram\.zram[0-9]+\.memory_efficiency_pct', '%'),
    ),
}
