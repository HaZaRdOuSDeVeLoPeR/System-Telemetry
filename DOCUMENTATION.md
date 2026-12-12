# System-Telemetry documentation

## 1. Architecture

The service is one root-owned process. `core.scheduler.Scheduler` owns the job schedule, the single shared `ThreadPoolExecutor`, the process-execution supervisor, and the cache manager. Collectors are registered by stable function name and return metric dictionaries; they do not write cache files or create their own worker pools.

```text
scheduler.json + devices/*.json
             |
       Configuration
             |
      Central scheduler
       /           \
 shared thread pool  process supervisor
       \           /
       registered collectors
             |
       result validation
             |
       CacheManager
       /     |      |      |        |          \
    cpu  memory  disk    gpu   graphics   development caches
```

## 2. Scheduling model

Every enabled job has an independent monotonic deadline. Jobs are initially due at service startup. The scheduler sorts due jobs by ascending numeric priority, then deadline and stable identity. It never submits a second instance of a running job. A deadline that passes while a job is running is skipped rather than queued as stale work. When the scheduler falls behind, it advances to the next future deadline and records the number of missed intervals.

The global `max_workers` setting controls the one thread pool. `max_pending_tasks` bounds additional outstanding work beyond the worker count. `max_subprocesses` controls the separate process supervisor. `execution_overrides` can select `thread` or `process` for a named `device.job` without adding per-device worker pools.

Python cannot safely terminate a running thread. A thread job's timeout is therefore a watchdog threshold measured from when its worker begins executing, not while it waits in the executor queue. Once exceeded, the scheduler marks that job's last-known metrics stale and discards its eventual result; the thread itself continues running until it returns. Use process execution for work that requires enforceable termination. Process-mode jobs are launched in their own process group and killed on timeout.

## 3. Configuration

`config/scheduler.json` contains global execution policy and the cache directory. Each `config/devices/<device>.json` contains a device identifier and a `jobs` array. Each job defines `name`, `collector`, `enabled`, `interval_ms`, `timeout_ms`, `priority`, optional `execution`, and optional collector-specific `settings`.

An execution value of `default` uses the global default, then the global `execution_overrides` entry for `device.job`. The configuration loader rejects duplicate jobs, invalid types, invalid intervals, and unknown execution modes. The optional top-level `diagnostics.enabled` flag defaults to `false`. When enabled, scheduler execution counters and timing details are written to `/run/system-telemetry/diagnostics.json`; they are never added to device telemetry caches. When disabled, no diagnostics manager, profiling counters, or diagnostics file is maintained. This release loads configuration at startup; live reload is not yet implemented.

## 4. Metric and cache model

Metric names use a hierarchical `device.*` namespace. A metric record contains `value`, `unit`, `source`, `collected_at`, and `stale`. The `job` field identifies the job that most recently published the metric so a failed collection can mark only that job's last-known metrics stale. A successful collection updates `collected_at` and clears `stale`; a failed collection preserves the last value and timestamp and sets `stale: true`. Job execution status is not persisted in device caches; optional diagnostics remain separate. Values loaded from a previous service lifetime are treated as stale until successfully refreshed. Device caches are independent:

- `/run/system-telemetry/cpu-telemetry.json`
- `/run/system-telemetry/memory-telemetry.json`
- `/run/system-telemetry/disk-telemetry.json`
- `/run/system-telemetry/gpu-telemetry.json`
- `/run/system-telemetry/graphics-telemetry.json`
- `/run/system-telemetry/development-telemetry.json`

The scheduler is the only cache writer. `CacheManager` serializes each device document to a uniquely named temporary file in the same directory, flushes the userspace stream, applies the target mode, and calls `os.replace()`. The rename is atomic because the temporary and destination files share a filesystem. `fsync()` is intentionally omitted: this guarantees atomic visibility, not persistence through sudden power loss. A failed collection marks the affected metrics stale but does not erase the last successful metric value or its collection timestamp.

## 5. Collection source policy

Source selection is an implementation-time research workflow, not a runtime fallback chain. For each metric, investigate device files first, then ioctl, native shared libraries, and CLI utilities. Select and document exactly one source for that metric. The unified `collectors/cpu.py`, `collectors/memory.py`, `collectors/disk.py`, `collectors/gpu.py`, `collectors/graphics.py`, and `collectors/development.py` modules preserve the relevant collection algorithms and metric catalogues while executing under the central scheduler. There is one registered entry point per collector module; no device-owned scheduler is used. See [SOURCE_SELECTION.md](docs/SOURCE_SELECTION.md) for the metric-by-metric decisions.

## 6. Current collectors

### CPU

- Identity, topology, cache capacities, per-policy frequency limits/current frequency.
- Per-CPU and aggregate utilization breakdown from `/proc/stat`.
- k10temp package/CCD and configured motherboard CPU temperatures.
- CPU Vcore and SoC voltage.
- zenergy per-core/socket energy counters and derived average power.
- hwmon chip availability status.

### Memory

- Comprehensive `/proc/meminfo` RAM/swap fields and `/proc/vmstat` counters.
- Memory PSI `some` and `full` scopes.
- DDR5/LPDDR5 SPD identity, capacity, ranks, bank groups, manufacturer/part number and CRC validation.
- DIMM temperatures and DRAM rail voltage.
- AMD UMC read/write bandwidth using `perf_event_open` counters.
- Raphael UMC timings through the `ryzen_smu_drv` SMN sysfs mailbox: userspace writes a register address request and reads the returned value; the operation reads SMN registers without modifying them. PM-table version/size metadata is collected by the same hourly job.
- Six dynamic PM-table voltage/clock readings (`vddcr_soc_v`, `vddcr_misc_v`, `fclk_mhz`, `uclk_mhz`, `mclk_mhz`, `cldo_vddp_v`) collected independently every three seconds where supported.

### Disk

- NVMe controller and namespace identity, capacity and queue geometry.
- Per-namespace read/write/merge/discard/flush counters, cumulative bytes, elapsed I/O times, rates and utilization.
- Controller-associated hwmon temperature sensors.
- NVMe SMART/Health Information via the read-only NVMe admin ioctl. The scheduler's root-owned service makes the separate privileged SMART snapshot timer unnecessary.

The public device namespace is `disk.*`, not `nvme.*`. The current disk implementation is NVMe-focused; SATA and other storage interfaces are not yet included.

### NVIDIA GPU

The NVIDIA collector is implemented in the unified `collectors/gpu.py` module and uses the same central scheduler, shared execution pool, metric model, and per-device cache as CPU, memory, and disk. It does not contain a private scheduler or worker pool. GPU metrics are published to `/run/system-telemetry/gpu-telemetry.json` under the `gpu.*` namespace.

The collector uses direct NVML calls through the optional `pynvml` Python binding for standard NVIDIA management telemetry, the NVIDIA driver-provided `libnvidia-api.so.1` query interface for core voltage/hotspot/memory temperature, and PCI sysfs for PCI identity and topology. It does not invoke `nvidia-smi`, connect to LACT, or require the LACT daemon. Systems without NVIDIA hardware can run the rest of System-Telemetry; GPU metrics remain unavailable.

The default GPU device selection is NVML index 0 and NVAPI physical-GPU index 0. Collector settings can select `gpu_index`, `nvapi_index`, or an exact `pci_bus_id` if a multi-GPU system needs explicit selection. NVML and NVAPI indices are separate interfaces and must be mapped deliberately on multi-GPU systems.

GPU jobs have independent deadlines:

| Job | Interval | Collection group |
|---|---:|---|
| `identity` | 1 hour | GPU identity, VBIOS, architecture, VRAM capacity, power constraints and PCI topology |
| `telemetry` | 1 second | GPU temperature/utilization, current clocks, power/energy, P-state, encoder/decoder, current PCIe link and throttle reasons |
| `memory_fan` | 3 seconds | VRAM used/free/reserved, enforced power limit, fan percentage and fan RPM |
| `sensors` | 2 seconds | NVAPI hotspot/memory temperatures and core voltage, plus GPU-associated hwmon readings and sensor status |
| `pcie_throughput` | 60 seconds | PCIe receive/transmit throughput |

PCIe throughput is deliberately isolated from the fast job. On the validated driver, each `nvmlDeviceGetPcieThroughput` call takes approximately 20 ms because it samples an internal counter over a 20 ms window. The RX and TX queries are separate calls. The metric is retained for v2.7.0 parity but sampled less frequently so it cannot delay ordinary GPU telemetry.

| Metric ID | Unit | Description | Source |
|---|---|---|---|
| `gpu.temperature_c` | °C | GPU edge temperature | NVML |
| `gpu.hotspot_temperature_c` | °C | GPU hotspot temperature | NVAPI thermal sensor structure |
| `gpu.memory_temperature_c` | °C | VRAM temperature | NVAPI thermal sensor structure |
| `gpu.voltage_v` | V | GPU core voltage | NVAPI voltage-rail status |
| `gpu.utilization_pct` | % | GPU utilization | NVML |
| `gpu.memory_utilization_pct` | % | Global device-memory utilization | NVML |
| `gpu.vram_used_mib` | MiB | VRAM used | NVML Memory v2 |
| `gpu.vram_reserved_mib` | MiB | VRAM reserved separately from used memory | NVML Memory v2 |
| `gpu.vram_free_mib` | MiB | VRAM free | NVML Memory v2 |
| `gpu.core_clock_mhz` | MHz | Graphics clock | NVML |
| `gpu.sm_clock_mhz` | MHz | SM clock | NVML |
| `gpu.memory_clock_mhz` | MHz | Memory clock | NVML |
| `gpu.video_clock_mhz` | MHz | Video clock | NVML |
| `gpu.power_w` | W | Instantaneous board power draw | NVML |
| `gpu.energy_j` | J | Cumulative GPU energy consumption | NVML |
| `gpu.power_limit_w` | W | Enforced power limit | NVML |
| `gpu.fan_speed_pct` | % | Fan speed percentage | NVML |
| `gpu.fan_speed_rpm` | RPM | Fan 0 RPM reading | NVML versioned fan API |
| `gpu.performance_state` | index | NVML performance state | NVML |
| `gpu.encoder_utilization_pct` | % | NVENC utilization | NVML |
| `gpu.decoder_utilization_pct` | % | NVDEC utilization | NVML |
| `gpu.pcie_rx_kb_s` | kB/s | PCIe receive throughput | NVML |
| `gpu.pcie_tx_kb_s` | kB/s | PCIe transmit throughput | NVML |
| `gpu.pcie_generation_current` | generation | Current negotiated PCIe generation | NVML |
| `gpu.pcie_width_current` | lanes | Current negotiated PCIe width | NVML |
| `gpu.throttle_reasons` | json | Human-readable current clock-event reason labels (for example, `GPU Idle`) | NVML |
| `gpu.sensors` | json | Supplementary labelled GPU hwmon temperature, fan and average-power readings | PCI-associated hwmon sysfs |
| `gpu.memory_chip_0_temperature_c` … `gpu.memory_chip_5_temperature_c` | °C | Individual VRAM-chip temperatures (null when unavailable) | NVAPI thermal v2 |
| `gpu.sensor_status.*` | bool / °C / count / text | Scalar NVAPI and hwmon availability, diagnostic core temperature, and query errors | NVAPI + hwmon |
| `gpu.name` | text | GPU model name | NVML |
| `gpu.uuid` | text | Stable GPU UUID | NVML |
| `gpu.pci_bus_id` | text | PCI bus address | NVML |
| `gpu.driver_version` | text | NVIDIA driver version | NVML |
| `gpu.architecture` | text | NVML architecture enumeration | NVML |
| `gpu.vbios_version` | text | GPU VBIOS version | NVML |
| `gpu.vram_total_mib` | MiB | Total VRAM capacity | NVML Memory v2 |
| `gpu.power_limit_min_w` | W | Minimum supported power limit | NVML |
| `gpu.power_limit_max_w` | W | Maximum supported power limit | NVML |
| `gpu.power_limit_default_w` | W | Default power limit | NVML |
| `gpu.pcie.*` | text / index / generation / lanes | Scalar PCI endpoint identity, driver, NUMA node, link capabilities, upstream bridge fields, and NVML maximum link capabilities | PCI sysfs + NVML |

NVAPI thermal temperatures are decoded from signed Q8.8 values; the core-voltage field is converted from microvolts to volts. Thermal v2 exposes the core, hotspot, and six individual VRAM-chip readings. `gpu.memory_temperature_c` is the maximum valid VRAM-chip reading, while `gpu.memory_chip_0_temperature_c` through `gpu.memory_chip_5_temperature_c` retain the individual readings. If thermal v2 is unavailable, the collector retries the compatible v1 structure; that older interface exposes only one memory reading, which is published as chip 0 while chips 1–5 remain null. The NVAPI core-temperature value is retained as `gpu.sensor_status.core_temperature_c` for comparison, while the published `gpu.temperature_c` uses NVML. Unsupported sensors remain null; the collector does not estimate hotspot or memory temperature from another source. PCIe endpoint and upstream-bridge properties are separate scalar `gpu.pcie.*` metrics rather than one nested JSON value. Retired aggregate `gpu.pcie` and `gpu.sensor_status` cache entries are removed during cache migration so old nested values cannot persist beside the scalar metrics. Clock-event reasons use NVML's current event-reason API and are published as human-readable labels rather than a raw bitmask object. The endpoint's maximum link generation is distinct from the system-constrained maximum reported by NVML; for example, a Gen4 GPU behind a Gen3 upstream bridge reports GPU maximum Gen4 and system maximum Gen3.

The optional Python binding is `nvidia-ml-py` (`pynvml` import). The NVIDIA driver must provide `libnvidia-ml.so.1` and `libnvidia-api.so.1`. LACT is not used; no LACT installation, service, socket, or package is required.


### Graphics stack

The graphics inventory preserves the v2.7.0 discovery behavior and metric groups. It runs as `graphics.inventory` once per hour with `execution: "process"`. The existing generic process supervisor launches `core.process_worker`; no graphics-specific worker, executor, or scheduler is added. The disposable process initializes and tears down the graphics APIs, then exits so driver/context state and library mappings do not remain in the long-lived service.

The collector probes:

- Vulkan loader version and physical-device identity/API versions through `libvulkan.so.1`.
- Headless OpenGL through an EGL device display/context and `libOpenGL.so.0`, matching the selected NVIDIA GPU by PCI BDF when NVML is available.
- OpenCL platforms and devices through `libOpenCL.so.1`.
- VA-API driver/profile/entrypoint support through the v2.7.0 `vainfo --display drm --device` probe.
- FFmpeg's compiled-in encoder and decoder lists through `ffmpeg -hide_banner -encoders` and `ffmpeg -hide_banner -decoders`.

FFmpeg enumeration is intentionally retained rather than replaced with a partial NVML utilization query: NVML encoder/decoder utilization reports current engine activity, not the installed codec implementation catalogue. The FFmpeg commands run only in the isolated hourly graphics process. Even a roughly 400 ms collection therefore contributes negligible average CPU time and cannot retain graphics contexts in the daemon. The FFmpeg result describes codecs compiled into that FFmpeg build; it does not prove that a specific device can successfully encode/decode a stream at runtime.

| Metric ID | Unit | Description |
|---|---|---|
| `graphics.vulkan` | json | Loader version and enumerated physical devices |
| `graphics.opengl` | json | Headless OpenGL version/vendor/renderer and EGL device identity |
| `graphics.opencl` | json | OpenCL platforms and device versions/types/memory |
| `graphics.video.vaapi` | json | VA-API driver and supported profile/entrypoint pairs |
| `graphics.video.ffmpeg` | json | FFmpeg compiled-in encoder and decoder names |
| `graphics.collection_timings_ms` | json | Per-API and total collection durations |

The process job has a 20-second supervisor timeout; individual video capability commands are bounded separately. Missing APIs or utilities are represented as unavailable results rather than preventing other graphics probes from running.

### Development stack

The development inventory runs as `development.inventory` once per hour in the shared thread pool. It invokes a fixed allowlist of local version commands using argument arrays (never a shell), with a per-command timeout. Executables are resolved through the systemd service process `PATH`; binaries available only in an interactive user shell or a user home directory protected by systemd will not be discovered unless the service environment is explicitly configured. It does not install packages, invoke package-manager update operations, start services, or intentionally access the network. A missing executable is represented by `available: false`; a present executable that times out or returns an error retains its path and records a bounded error message.

The catalogue covers Clang/GCC/G++, Rust, Go, Zig, Swift, Python and its common environment tools, Java/Javac/Maven/Gradle, Node/npm/pnpm/Yarn/Bun/Deno, Ruby/Perl/PHP/Composer, .NET, R, Julia, CMake/Ninja/Meson/Make, Git, VS Code/VSCodium, Docker/Podman, Kubernetes client, Terraform, and Ansible. Each tool is represented as a grouped `development.<tool>` object with `available`, `version`, and `path` properties; an `error` property is included only when a discovered executable cannot provide a version. Each property retains its own metric metadata (`value`, `unit`, `source`, `collected_at`, `stale`, and `job` when available). The inventory is a complete snapshot, so a successful refresh replaces the previous development inventory and removes properties no longer emitted by the collector.

## 8. Installation and service

`install.sh` installs the program under `/usr/lib/system-telemetry`, replaces the configuration tree under `/etc/system-telemetry`, installs one systemd unit, and enables the service. The service creates `/run/system-telemetry` through `RuntimeDirectory` and starts at boot. The installer performs a clean replacement of the installed program and shipped configuration. Back up `/etc/system-telemetry` before upgrading if you have customized job settings; restore or merge those settings into the new device configuration files after installation.

The service currently runs as root to support hardware interfaces. systemd filesystem protections are enabled, with a narrowly scoped writable exception for the SMN sysfs mailbox. `RuntimeDirectoryPreserve=yes` retains the cache when the service stops or is uninstalled, but `/run` is volatile and the cache is cleared at reboot. The sandbox policy will need to be revisited as additional device interfaces are introduced; do not assume the current `ReadOnlyPaths` policy is sufficient for every future collector.

## 9. Validation and limitations

Run configuration validation with `python telemetry.py --check-config` and unit tests with `python -m unittest discover -s tests -v`.

Current limitations:

- No live configuration reload.
- Network and general motherboard collectors remain future integrations.
- CPU utilization, energy-derived power, and DRAM bandwidth require successive samples before rates can be published.
- Ryzen SMU/UMC register decoding is generation-specific; the current implementation targets the Raphael layout used by this machine.
- Thread-mode timeouts cannot forcibly terminate a blocked Python thread.
- Cache atomic replacement does not call `fsync()`; it guarantees atomic visibility, not persistence through sudden power loss.
- Hardware availability and metric coverage are intentionally machine-specific.
