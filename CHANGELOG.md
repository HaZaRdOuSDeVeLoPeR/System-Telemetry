# Changelog

## 3.0.0 — Initial rewrite

- Replace the v2.x job/configuration model with one central scheduler and one global bounded thread pool.
- Add globally supervised subprocess execution for jobs requiring process isolation.
- Split configuration into one scheduler file and independent device files.
- Publish independent CPU, memory, and disk JSON caches using unique temporary files and atomic `os.replace()`.
- Introduce a registered collector interface and hierarchical `device.*` metric names.
- Add initial procfs/sysfs/hwmon collectors for CPU, memory, and NVMe-backed disk telemetry.
- Add systemd service and installation scripts.

## 3.0.1 — Unified device collectors and optional diagnostics

- Consolidate CPU, memory, and NVMe-backed disk collection into one unified module per device (`cpu.py`, `memory.py`, and `disk.py`), using the original System-Telemetry-Telegraf collection algorithms.
- Restore per-CPU utilization breakdown, cache capacities, per-policy frequency, k10temp/NCT sensor readings, zenergy per-core/socket energy and average power.
- Restore comprehensive meminfo and vmstat fields, SPD DIMM identity/CRC decoding, DIMM temperature, DRAM rail voltage, AMD UMC DRAM bandwidth, Raphael UMC timing decode, and PM-table clocks/rails.
- Restore NVMe controller/namespace geometry, detailed block I/O/discard/flush counters and rates, controller temperatures, and read-only SMART/Health Log ioctl collection.
- Rename the public NVMe device cache and metric namespace to `disk.*`; no separate SMART timer or collector service is required.
- Keep all job timing and execution in the central scheduler; device collectors contain no private schedulers or worker pools.
- Read NVMe SMART/Health data directly through the read-only admin ioctl, with no snapshot writer or secondary service.
- Add globally configurable diagnostics, disabled by default and written separately to `diagnostics.json` when enabled.
- Remove duplicate collection paths and retain one implementation per device; add regression tests against the migrated collection algorithms.
- Read Raphael SMN registers through the documented sysfs mailbox protocol and separate the hourly full controller snapshot from the six three-second PM-table readings.
- Measure job timeouts from actual worker start rather than executor submission, excluding queue wait time.
- Validate collector registrations before installation and preserve the volatile runtime cache when the service is stopped or uninstalled.

## 3.0.2 — Added Comprehensive GPU Telemetry using NvML and NvAPI Library

- Add a unified NVIDIA GPU collector using direct NVML, NVIDIA NVAPI sensor queries, and PCI sysfs; no LACT daemon or `nvidia-smi` subprocess is required.
- Restore the v2.7.0 GPU metric catalogue, including GPU/memory utilization, clocks, VRAM reserved memory, power/energy/limits, fan telemetry, encoder/decoder utilization, PCIe link and throughput, throttle reasons, hardware sensors, and device inventory.
- Collect GPU core voltage, hotspot temperature, and memory temperature through the NVIDIA driver-provided NVAPI query interface where supported.
- Publish PCIe topology and sensor availability as individual scalar metrics instead of large nested JSON values; remove retired aggregate cache entries during migration, expose all six NVAPI VRAM-chip temperatures, and define memory temperature as the maximum valid chip reading.
- Decode GPU clock-event reasons using NVML's event-reason API and publish human-readable labels instead of the raw mask and generic `All` flag.
- Separate fast GPU telemetry, slower VRAM/fan readings, NVAPI/hwmon sensors, static inventory, and expensive PCIe throughput into independently scheduled jobs.

## 3.0.3 — Added Graphics and Development Stack Availability Logging

- Add hourly graphics-stack discovery for Vulkan, headless EGL/OpenGL, OpenCL, VA-API, and FFmpeg encoder/decoder catalogues, isolated in the existing supervised subprocess execution mode.
- Add hourly development-stack inventory for common compilers, runtimes, package/build tools, editors, and container/deployment clients using bounded version-only commands in the shared thread pool.
- Resolve Visual Studio Code versions through installed package metadata without launching the editor as root.
- Group development-tool cache properties under per-tool objects, preserving metric metadata and migrating legacy flat entries.