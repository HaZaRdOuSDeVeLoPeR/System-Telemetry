from . import cpu, gpu, memory, nvme, graphics, network, sensors

FUNCTIONS = {
    'cpu.collect_static': cpu.collect_static,
    'cpu.collect_dynamic': cpu.collect_dynamic,
    'gpu.collect_dynamic': gpu.collect_dynamic,
    'gpu.collect_static': gpu.collect_static,
    'memory.collect_dynamic': memory.collect_dynamic,
    'memory.collect_static': memory.collect_static,
    'nvme.collect_temperature': nvme.collect_temperature,
    'nvme.collect_health': nvme.collect_health,
    'sensors.collect_readings': sensors.collect_readings,
    'graphics.collect_identity': graphics.collect_identity,
    'graphics.collect_apis': graphics.collect_apis,
    'graphics.collect_video': graphics.collect_video,
    'network.collect_inventory': network.collect_inventory,
    'network.collect_counters': network.collect_counters,
    'network.collect_addressing': network.collect_addressing,
    'network.collect_wifi': network.collect_wifi,
    'network.collect_public_ip': network.collect_public_ip,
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
        'gpu.temperature_c': '°C', 'gpu.utilization_pct': '%', 'gpu.vram_used_mib': 'MiB',
        'gpu.core_clock_mhz': 'MHz', 'gpu.memory_clock_mhz': 'MHz', 'gpu.power_w': 'W',
        'gpu.memory_utilization_pct': '%', 'gpu.fan_speed_pct': '%',
        'gpu.power_management_mode': 'text', 'gpu.performance_state': 'index',
        'gpu.encoder_utilization_pct': '%', 'gpu.decoder_utilization_pct': '%',
        'gpu.fan_speed_rpm': 'RPM', 'gpu.voltage_mv': 'mV',
        'gpu.power_limit_w': 'W', 'gpu.sensors': 'json',
    },
    'gpu.collect_static': {
        'gpu.name': 'text', 'gpu.architecture': 'text', 'gpu.vbios_version': 'text',
        'gpu.vram_total_mib': 'MiB', 'gpu.vram_type': 'text', 'gpu.vram_vendor': 'text',
        'gpu.power_limit_min_w': 'W',
        'gpu.power_limit_max_w': 'W', 'gpu.power_limit_default_w': 'W',
    },
    'memory.collect_dynamic': {'memory.ram_used_mib': 'MiB', 'memory.ram_available_mib': 'MiB', 'memory.swap_used_mib': 'MiB'},
    'memory.collect_static': {'memory.ram_total_mib': 'MiB', 'memory.swap_total_mib': 'MiB'},
    'nvme.collect_temperature': {'storage.temperature_c': '°C'},
    'sensors.collect_readings': {'sensors.readings': 'json'},
    'nvme.collect_health': {
        'storage.endurance_used_pct': '%', 'storage.endurance_remaining_pct': '%',
        'storage.total_reads_tb': 'TB', 'storage.total_writes_tb': 'TB',
        'storage.controllers': 'json',
        'storage.available_spare_pct': '%', 'storage.spare_threshold_pct': '%',
        'storage.critical_warning': 'bitfield', 'storage.power_cycles': 'count',
        'storage.power_on_hours': 'hours', 'storage.unsafe_shutdowns': 'count',
        'storage.media_errors': 'count', 'storage.error_log_entries': 'count',
        'storage.controller_busy_minutes': 'minutes',
        'storage.warning_temperature_time_min': 'minutes',
        'storage.critical_temperature_time_min': 'minutes',
    },
    'graphics.collect_identity': {
        'graphics.gpu.available': 'bool', 'graphics.gpu.name': 'text', 'graphics.gpu.uuid': 'text', 'graphics.gpu.pci': 'json',
        'graphics.gpu.driver_version': 'text', 'graphics.gpu.vbios_version': 'text',
        'graphics.gpu.vram_total_mib': 'MiB', 'graphics.gpu.pcie_link': 'json',
    },
    'graphics.collect_apis': {'graphics.opencl': 'json', 'graphics.opengl': 'json', 'graphics.vulkan': 'json'},
    'graphics.collect_video': {'graphics.video.vaapi': 'json', 'graphics.video.ffmpeg': 'json'},
    'network.collect_inventory': {'network.interfaces': 'json'},
    'network.collect_counters': {'network.interface_counters': 'json'},
    'network.collect_addressing': {'network.addressing': 'json'},
    'network.collect_wifi': {'network.wifi': 'json'},
    'network.collect_public_ip': {'network.public_ipv4': 'text', 'network.public_ipv6': 'text'},
}


# These outputs are valid only when their corresponding optional sensor is
# explicitly configured. The collector omits unconfigured sensor metrics.
OPTIONAL_OUTPUTS = {
    'cpu.collect_dynamic': {
        'cpu.temperature_c', 'cpu.voltage_v', 'cpu.power_w',
    },
}
