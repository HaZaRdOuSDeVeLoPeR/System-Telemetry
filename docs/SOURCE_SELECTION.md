# Collection source decisions

Source selection is an implementation-time research workflow, not a runtime fallback chain. For each metric, the implementation investigates device files first, then ioctl, native shared libraries, and CLI utilities. Exactly one source is selected for a metric and used at runtime.

| Device | Metric group | Selected interface | Notes |
|---|---|---|---|
| CPU | Identity | `/proc/cpuinfo` | Vendor, model, family, stepping, and microcode. |
| CPU | Topology and cache | CPU sysfs | Online CPU list, package/core topology, and cache index descriptors. |
| CPU | Frequency | cpufreq sysfs | Per-policy current/minimum/maximum frequency, with per-CPU cpufreq sysfs layout support. |
| CPU | Utilization | `/proc/stat` | Per-CPU and aggregate user/system/total percentages from consecutive samples, matching the configured metric field set. |
| CPU | Temperature | hwmon sysfs | k10temp Tctl/Tccd1 labels. |
| CPU | Voltage | hwmon sysfs | NCT6687 CPU Vcore and SoC voltage labels, scaled to volts. |
| CPU | Energy and power | zenergy hwmon energy counters | Per-core and socket joules; average watts derived from consecutive energy samples and monotonic elapsed time. |
| CPU | Sensor availability | hwmon sysfs | Presence of configured k10temp and nct6687 chips; zenergy availability is reported by the energy collection. |
| Memory | RAM and swap | `/proc/meminfo` | Comprehensive memory fields normalized to bytes. |
| Memory | VM statistics | `/proc/vmstat` | Page faults, major faults, paging, swap, reclaim, compaction and OOM counters. |
| Memory | Pressure | `/proc/pressure/memory` | `some`/`full` averages and cumulative stall time. |
| Memory | DIMM identity | SPD EEPROM sysfs | DDR5/LPDDR5 base-module decoding, capacity, ranks, bank groups, manufacturer/part number and CRC validity. No OC profile decoding. |
| Memory | DIMM temperature | SPD device hwmon sysfs | Temperature associated with each discovered SPD device. |
| Memory | DRAM rail voltage | hwmon sysfs | NCT6687 DRAM rail sensor, scaled to volts. |
| Memory | DRAM bandwidth | AMD UMC `perf_event_open` | Read/write UMC counters, PMU format descriptors and multiplex scaling; aggregated across accessible channels. |
| Memory | Memory-controller timings | `ryzen_smu_drv` SMN sysfs mailbox (`smn` attribute) | Userspace writes the register address request and reads the returned value; the transaction reads SMN registers without modifying them. Raphael UMC timing/register decoding; unsupported generations or unavailable registers are omitted. Collected by the hourly controller job. |
| Memory | PM-table metadata | ryzen_smu PM-table version/size sysfs attributes | Version and table-size metadata; collected with the full PM-table snapshot by the hourly controller job. |
| Memory | Controller clocks/rails | read-only ryzen_smu PM-table sysfs | Version- and size-checked PM-table values; the hourly controller snapshot includes all supported fields, while the six configured voltage/clock fields are independently refreshed every three seconds. |
| Disk | Controller/namespace inventory | NVMe and block sysfs | Controller identity, namespace capacity, logical/physical block sizes and queue geometry. |
| Disk | I/O counters and throughput | block sysfs `stat` | Read/write/merge/discard/flush counters, cumulative bytes, time counters, rates and utilization. |
| Disk | Temperature | NVMe-associated hwmon sysfs | Associate hwmon devices with controllers using resolved sysfs ancestry. |
| Disk | SMART health | NVMe admin ioctl, Get Log Page | Read-only SMART/Health Information log; no `nvme-cli` subprocess and no modifying command. |
| GPU | Device identity and inventory | NVML + PCI sysfs | NVML device identity, driver/VBIOS/architecture, VRAM capacity and power constraints; PCI sysfs supplies endpoint IDs, kernel driver, NUMA and upstream bridge topology. |
| GPU | Temperature, utilization, clocks and power | NVML | Direct `pynvml` calls; no `nvidia-smi` subprocess. GPU edge temperature is the NVML GPU sensor. |
| GPU | VRAM usage and reserved memory | NVML `nvmlDeviceGetMemoryInfo_v2` | Versioned memory structure preserves `reserved` separately from `used`; v1 is retained as a binding/driver compatibility path when v2 is unavailable. |
| GPU | Energy and power limit | NVML | Total energy is converted from millijoules to joules; power draw and enforced power limit are converted from milliwatts to watts. |
| GPU | Fan and video engines | NVML | Fan percentage, versioned fan RPM, and NVENC/NVDEC utilization. |
| GPU | PCIe link and throughput | NVML | Current/system/GPU maximum link generation and width; RX/TX throughput is isolated in a 60-second job because each API query incurs an approximately 20 ms sampling interval on this driver. |
| GPU | Clock-throttle reasons | NVML current clock-event reason API | Decode the event bitmask into explicit human-readable labels; omit the generic `All` flag and report `None` when no event reason is active. |
| GPU | Hotspot, per-chip VRAM temperature and core voltage | NVIDIA NVAPI (`libnvidia-api.so.1`) | Thermal v2 returns core, hotspot, and six VRAM-chip temperatures as signed Q8.8 values; the aggregate memory temperature is the maximum valid chip reading. A v1 compatibility retry exposes one memory reading as chip 0. Voltage is decoded from microvolts. No LACT socket or daemon. |
| GPU | Supplementary hardware sensors | GPU-associated hwmon sysfs | Read labelled temperature, fan and average-power inputs associated with the selected PCI device. |

| Domain | Metric group | Selected interface | Notes |
|---|---|---|---|
| Graphics | Vulkan inventory | `libvulkan.so.1` | Enumerates loader version and physical devices inside a disposable process. |
| Graphics | OpenGL inventory | EGL device platform + `libOpenGL.so.0` | Creates a headless context and queries version/vendor/renderer; matches the selected NVIDIA device by PCI BDF when available. |
| Graphics | OpenCL inventory | `libOpenCL.so.1` | Enumerates platforms and devices without creating compute contexts. |
| Graphics | VA-API capabilities | `vainfo --display drm --device` | Preserves the v2.7.0 profile/entrypoint catalogue; command runs only in the isolated hourly graphics process. |
| Graphics | Encoder/decoder catalogue | FFmpeg `-encoders` and `-decoders` | Reports compiled-in FFmpeg implementations, not runtime device validation; retained because NVML utilization is not a codec capability catalogue. |
| Development | Local tool versions | Fixed argv-based `--version`/equivalent commands resolved through `PATH` | One-hour inventory of installed compilers, language runtimes, build tools, editors, and container/deployment clients; bounded per-command timeout, no shell. |

The NVAPI thermal/voltage query interface is currently validated against the machine's NVIDIA driver and GPU. Unsupported readings remain unavailable; no temperature or voltage is inferred from another metric. PCIe endpoint/upstream-bridge properties and NVAPI/hwmon availability are published as scalar metrics so each value retains the common metric envelope.

The original collection algorithms are implemented in one unified module per device. The original collector-owned scheduling loops are not retained; the central scheduler owns all deadlines and execution capacity.
