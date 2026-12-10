# System Telemetry

**Version:** 2.7.0
**Platform:** Linux
**Runtime:** Python 3.10+ (standard library; optional `nvidia-ml-py` for NVIDIA GPU telemetry)
**Service manager:** systemd system service (machine-wide)

System Telemetry is a lightweight, modular, distribution-independent Linux
telemetry collector. It periodically reads CPU, GPU, memory, network, sensor,
graphics-stack, and NVMe information and publishes a compact JSON snapshot at
`/run/system-telemetry/metrics.json`.

The collector starts at boot as a system service. Network counter history is
kept in process memory, and completed jobs plus timeout/failure updates are
batched into at most one atomic cache replacement per scheduler tick. The
cache is intentionally world-readable and is the interface for Fastfetch,
shell prompts, scripts, dashboards, and other local consumers.

------------------------------------------------------------------------

## Contents
1.  [Design and architecture](#design-and-architecture)
2.  [Project layout](#project-layout)
3.  [Requirements](#requirements)
4.  [Installation](#installation)
5.  [Configuration](#configuration)
6.  [Running and managing the
    service](#running-and-managing-the-service)
7.  [Telemetry metrics](#telemetry-metrics)
8.  [Reading the cache](#reading-the-cache)
9.  [Cache format and reliability](#cache-format-and-reliability)
10. [Adding a collector](#adding-a-collector)
11. [Performance and gaming
    considerations](#performance-and-gaming-considerations)
12. [Troubleshooting](#troubleshooting)
13. [Uninstallation](#uninstallation)

------------------------------------------------------------------------

## Design and architecture

### Design goals

-   **One source of truth:** all collected readings are published in
    `metrics.json`.
-   **Job-centric scheduling:** each configured job has one function,
    one refresh interval, and one timeout.
-   **Multi-metric collectors:** one function may return several
    metrics; they are collected and committed together.
-   **Modularity:** collector implementations are separated by
    hardware/domain.
-   **Generic scheduler:** adding a collector does not require changes
    to the scheduler.
-   **Low-overhead concurrency:** collection jobs run in a bounded
    `ThreadPoolExecutor`; lightweight telemetry calls do not create a
    new Python process for every sample.
-   **Per-job deadlines:** overdue jobs are marked stale and their late
    results are discarded. Python cannot forcibly terminate a running
    thread, so the worker slot remains occupied until that collector
    returns.
-   **Validated output:** returned metric IDs and units are checked
    against the registry before they are committed.
-   **Atomic cache writes:** consumers never intentionally observe a
    partially written JSON document.
-   **Runtime configuration reload:** job additions, removals, and
    job-level setting changes can be applied without restarting the
    service.

### Component overview

``` text
telemetry-config.json
        |
        v
  Configuration loader
  - validates jobs
  - resolves registered functions
        |
        v
  Generic scheduler --------------------------+
  - checks each job interval                  |
  - enforces worker-slot limit                |
  - enforces each job timeout                 |
  - reloads configuration                     |
        |                                     |
        v                                     |
  ThreadPoolExecutor worker                   |
  - invokes one collector function            |
  - may run a bounded hardware utility        |
        |                                     |
        v                                     |
  Collector modules                           |
  - cpu.py                                    |
  - gpu.py                                    |
  - memory.py                                 |
  - nvme.py                                   |
  - graphics.py                               |
  - network.py                                |
        |                                     |
        v                                     |
  Result validation <-------------------------+
  - exact expected metric IDs
  - expected units
        |
        v
  Central cache writer
  - updates metrics
  - writes temporary JSON
  - compact JSON + batched atomic replace (no fsync)
        |
        v
/run/system-telemetry/metrics.json
        |
        +------ Fastfetch
        +------ Oh My Posh
        +------ shell scripts
        +------ dashboards / other applications
```

### The job model

A **job** is the scheduler's unit of work. Every configured job defines:

| Property | Meaning |
|---|---|
| Job ID | Unique configuration/cache source identifier |
| `function` | One registered collector function |
| `interval_ms` | How often the job is scheduled |
| `timeout_ms` | Maximum execution time allowed for that job |
| `enabled` | Whether the scheduler should run the job |

The architecture maintains this invariant:

-   Every configured job uses exactly one function.
-   No two configured jobs use the same function.
-   Every configured function is present in the explicit registry.
-   Every registered function has an output definition.
-   A function may produce one or several metrics.
-   A registered function does not have to be configured as a job yet.

For example, `gpu.collect_dynamic` is one job function. It collects GPU
temperature, utilization, VRAM usage, clocks, and power in one
execution. Those metrics therefore share one schedule and one timeout.

The scheduler does not contain a fixed list of job IDs or collector
functions. It reads the job definitions from configuration and resolves
function names only through the explicit allow-listed registry in
`helpers/registry.py`. It does not execute arbitrary function names
from configuration.

### Thread-pool workers and concurrency

The scheduler is the central supervisor and cache writer. It owns one
`ThreadPoolExecutor` with `worker_count` threads and submits due jobs to
that bounded pool. A thread invokes the registered collector directly
inside the service process; the scheduler does not spawn a Python child
process for each collection.

Workers return results or exceptions through `Future` objects. They do
not write the shared cache themselves. Only the scheduler validates
results and updates the cache, so concurrent collectors cannot race on
cache writes.

`worker_count` limits concurrent collection calls; it is not a CPU-core
affinity setting. Threads share the service process and its memory. This
is appropriate for the current collectors, which primarily read sysfs,
procfs, network state, or wait for bounded external utility calls. The
Python GIL is not a concern for these predominantly I/O-bound tasks.

Each job has a scheduler deadline. If its future has not completed by
that deadline, the scheduler marks its metrics stale with a timeout
error and discards any eventual late result. **A running Python thread
cannot be safely force-killed.** The timed-out future therefore remains
tracked and occupies its worker slot until it returns; the same job is
not resubmitted while that earlier call is still running. Collectors
must keep external commands bounded using `settings["timeout_ms"]` (or
a smaller operation-specific timeout) and must not perform unbounded
blocking operations.

`graphics_static` is the exception to the in-process execution model. The
scheduler launches `helpers/graphics_worker.py` in a separate Python process;
the worker imports the graphics collector, performs discovery, serializes its
result, and exits. This releases its private allocations and graphics-driver
mappings instead of retaining them in the long-lived daemon. The parent applies
a bounded timeout, kills the worker's entire process group on expiry, rejects
non-zero exits and malformed output, and reports failures through the normal
job failure path. The main daemon retains only the returned metric data.

On service shutdown, queued futures are cancelled and the executor
waits for already-running collectors to finish. The graphics subprocess is
bounded by its own timeout and is cleaned up as a process group if it expires.

### Configuration reload

The scheduler checks the configuration file periodically. Valid job
changes are reloaded while the service is running. This includes adding
or removing jobs and changing job-level settings such as function,
interval, timeout, and enabled state. Changes to `interval_limits` are also
validated and applied during configuration reload; a policy change that makes
an existing job interval invalid is rejected as a whole.

The following global settings require a service restart if changed:

-   `worker_count`
-   `cache_path`
-   `lock_path`

A reload that attempts to change one of these settings is rejected and
logged. Other valid configuration changes can still be applied by a
later edit/reload.

------------------------------------------------------------------------

## Project layout

The source package is arranged as follows:

``` text
system-telemetry/
├── telemetry.py
├── collectors/
│   ├── __init__.py
│   ├── cpu.py
│   ├── gpu.py
│   ├── graphics.py
│   ├── memory.py
│   ├── network.py
│   ├── nvme.py
│   └── sensors.py
├── helpers/
│   ├── common.py
│   ├── graphics_worker.py
│   ├── lact.py
│   ├── nvml.py
│   └── registry.py
├── installables/
│   ├── configs/
│   │   ├── telemetry-config.json
│   │   ├── telemetry-config.schema.json
│   │   └── telemetry-schema.json
│   ├── service/
│   │   └── system-telemetry.service
├── tests/
├── tools/
│   ├── test_lact.py
│   └── test_nvml.py
├── pytest.ini
├── requirements.txt
├── install.sh
├── uninstall.sh
├── LICENSE
├── CONTRIBUTING.md
├── CHANGELOG.md
├── DOCUMENTATION.md
└── README.md
```

| File | Purpose |
|---|---|
| `telemetry.py` | Configuration validation, scheduling, worker lifecycle, timeout handling, result validation, cache writing, and CLI entry point |
| `helpers/registry.py` | Explicit function allow-list, expected metric/unit definitions, and static/dynamic interval classes |
| `helpers/graphics_worker.py` | One-shot subprocess entry point for isolated graphics capability discovery |
| `helpers/common.py` | Shared subprocess and metric helpers |
| `collectors/cpu.py` | static and dynamic CPU telemetry collectors |
| `collectors/gpu.py` | NVIDIA GPU static/dynamic telemetry through direct NVML and sysfs/hwmon |
| `helpers/nvml.py` | Shared NVML initialization, device discovery, direct query helpers and error isolation |
| `collectors/memory.py` | RAM, swap, memory-pressure and zram collectors |
| `collectors/nvme.py` | NVMe temperature and SMART health via `nvme-cli` |
| `collectors/sensors.py` | General numeric lm-sensors readings |
| `collectors/graphics.py` | Static graphics API and video capabilities; GPU identity remains in `gpu_static` |
| `collectors/network.py` | Network interfaces, counters, addressing, Wi-Fi, and public IP |
| `tests/` | Unit tests for core behavior, collectors, parser behavior, and registry contracts |
| `tools/test_nvml.py` | Standalone NVML/sysfs diagnostic and sensor-validation harness |
| `tools/test_lact.py` | Read-only LACT dynamic sensor diagnostic harness |
| `pytest.ini` | Restricts default pytest discovery to the automated test suite under `tests/` |
| `requirements.txt` | Python NVML binding dependency (`nvidia-ml-py`) |
| `telemetry-config.json` | Runtime job and global configuration |
| `telemetry-config.schema.json` | JSON Schema for configuration structure |
| `telemetry-schema.json` | JSON Schema for the generated cache |
| `system-telemetry.service` | systemd system service template |

The installed layout used by the service is:

``` text
/usr/lib/system-telemetry/
├── telemetry.py
├── collectors/
├── helpers/
└── tools/

/etc/system-telemetry/
├── telemetry-config.json
├── telemetry-config.schema.json
└── telemetry-schema.json

/etc/systemd/system/
└── system-telemetry.service


/run/system-telemetry/
├── metrics.json
└── collector.lock
```

The lock file is used to prevent two collector instances from running
against the same configured cache/lock path. Do not delete or edit the
cache while the collector is running.

------------------------------------------------------------------------

## Requirements

### Required runtime components

- **Linux** with the `/proc` and `/sys` virtual filesystems available. The
  collectors read kernel-exposed CPU, memory, network, hardware, and device
  information from these interfaces.
- **Python 3.10 or newer.** The core collector uses the Python standard
  library. NVIDIA GPU telemetry additionally requires the `nvidia-ml-py`
  distribution (`pynvml` import); systems without NVIDIA GPUs can run without
  that optional dependency.
- **systemd** with `systemctl`, because the supplied installer deploys and
  manages a machine-wide system service.
- **Root privileges for installation and service execution.** The service
  runs as root to read hardware interfaces and device information consistently.

The NVIDIA telemetry backend uses the `nvidia-ml-py` Python distribution (imported as `pynvml`) when NVIDIA GPU telemetry is required. The rest of the application uses the Python standard library. `jq` is optional and
recommended only for convenient command-line inspection of the JSON cache.
The `jsonschema` Python package is also optional; it is useful if you want to
validate the published cache against `telemetry-schema.json` using an external
JSON Schema validator. Neither package is needed to run the collector or use
`--check-config`.

### Optional hardware and system utilities

The default configuration enables all 15 jobs. External utilities below are **feature-specific optional dependencies**. A missing utility makes
the associated metric or job unavailable/stale; it does not prevent the daemon
or unrelated collectors from running. Install only the tools for the metrics
you want, or disable jobs that do not apply to your hardware.

| Utility / interface | Used for | Required when |
| --- | --- | --- |
| `nvidia-ml-py` (`pynvml`) | Direct NVML access for NVIDIA identity and telemetry | NVIDIA GPU telemetry is desired |
| `sensors` (`lm-sensors`) | CPU temperature and general numeric hardware sensor readings (`sensors -j`) | at least one `global.cpu_sensors` entry is configured or `sensors_readings` is enabled |
| `nvme` (`nvme-cli`) | NVMe SMART/Health log in JSON, including lifetime and since-boot I/O counters; fallback NVMe temperature | Either NVMe job is enabled |
| `lspci` (`pciutils`) | PCI device names and identifiers for network adapter inventory | PCI names in network inventory are desired |
| `ip` (`iproute2`) | Interface addresses and default IPv4/IPv6 routes | Network addressing details are desired |
| `iw` (`iw`) | Wireless interface and Wi-Fi link information | Wi-Fi telemetry is desired |
| `curl` | Public IPv4/IPv6 lookup through ipify | Public IP telemetry is enabled |
| `libvulkan.so.1` | Vulkan instance-version query through direct `ctypes` calls | Vulkan capability reporting is desired |
| `libEGL.so.1`, `libOpenGL.so.0` | Headless EGL/OpenGL version query through direct `ctypes` calls | OpenGL capability reporting is desired |
| `libOpenCL.so.1` | OpenCL platform-version query through direct `ctypes` calls | OpenCL capability reporting is desired |
| `vainfo` (`libva-utils`) | VA-API profiles and entrypoints | VA-API capability reporting is desired |
| `ffmpeg` | Available software/hardware encoders and decoders | Codec capability reporting is desired |
| `/proc/stat`, `/proc/meminfo` | CPU utilization, RAM, and swap readings | Provided by the Linux kernel; no package required |
| `/sys/class/nvme`, `/sys/class/hwmon`, `/sys/class/net`, `/sys/bus/pci` | NVMe, sensor, network, and PCI device discovery/readings | Provided by the Linux kernel; availability depends on hardware and drivers |

NVIDIA telemetry talks directly to NVML through `pynvml`; it does not use
`nvidia-smi` or another command-line GPU monitoring wrapper. LACT is an optional
read-only socket fallback for explicitly configured hotspot/VRAM temperatures
only. The NVML binding is optional on systems without NVIDIA GPUs. Unsupported
NVML functions or sensors produce null metric values rather than fabricated
readings.

### Example packages on Arch-based distributions

Package names differ across distributions. On Arch-based systems, the common
packages corresponding to the optional utilities above are:

```sh
sudo pacman -S lm_sensors nvme-cli pciutils iproute2 iw curl libva-utils ffmpeg python-nvidia-ml-py
```

Install the `nvidia-ml-py` Python package in the Python environment used by the service (on Arch, use a distribution package if available, or install it into an appropriately managed system Python environment). NVIDIA driver packages provide `libnvidia-ml.so.1`. The installer does not invoke a package manager or install Python dependencies automatically.

### NVMe SMART access

NVMe health data is collected with `nvme-cli` using its JSON output:

```sh
nvme log smart /dev/nvme0 --output-format=json
```

The system service runs as root, so no `sudoers` entry is required. Install
`nvme-cli` when NVMe health telemetry is desired. Controllers are discovered
through `/sys/class/nvme`; `global.nvme_devices` can optionally provide an
explicit list of controller device paths. Missing optional SMART fields are
represented as `null`, not zero.

### First-run configuration

Before relying on all metrics, review:

- `global.cpu_sensors` to explicitly map optional CPU temperature, voltage, and power metrics to exact sensor identifiers from `sensors.readings`. It defaults to an empty object.
- `global.memory_sensors` to map optional RAM temperature telemetry to an exact `sensors -j` identifier. It defaults to an empty object.
- `global.gpu_sensors` to map optional GPU hotspot and VRAM temperature metrics to exact keys from LACT's `device_stats` response, and optionally enable GPU core voltage using its `voltage.gpu` field. It defaults to an empty object; LACT remains optional.
- `global.nvme_sysfs_name` (defaults to `auto`) and `global.nvme_devices` if
  controller discovery needs an override.
- The enabled jobs for hardware and utilities available on your machine.

The system service runs as root and invokes `nvme-cli` directly. Install
`nvme-cli` and ensure the configured controller device exists when NVMe SMART
health collection is enabled.

### Verify

```sh
systemctl status system-telemetry.service
python3 /usr/lib/system-telemetry/telemetry.py --check-config
python3 /usr/lib/system-telemetry/telemetry.py --list-jobs
```

`--list-jobs` displays every configured job with its function, registered
static/dynamic interval class, enabled state, interval, and timeout, followed by registered collector functions
that are not currently configured. Both `--check-config` and
`--list-jobs` accept `--config PATH` to inspect an alternate configuration.

The cache is written to:

```text
/run/system-telemetry/metrics.json
```

The supplied configuration defines 15 jobs. The registry declares the available metric outputs across its collector functions; metrics are published
when their corresponding jobs have run, and some values may be null or absent
when hardware or optional utilities are unavailable. Some values may be unavailable
on hardware without the corresponding device, driver, or optional utility.

------------------------------------------------------------------------

## Installation

Clone or download this repository, inspect the configuration defaults, then
run the installer from the project directory:

```sh
sudo ./install.sh
```

The installer places the application in `/usr/lib/system-telemetry`, the
configuration and schemas in `/etc/system-telemetry`, and the system unit in
`/etc/systemd/system`. Every installation replaces
`/etc/system-telemetry/telemetry-config.json` with the configuration shipped
in the repository. Preserve any custom settings separately before installing;
the installer does not back up or migrate the existing configuration. For a
clean version replacement, run the repository's
`uninstall.sh`, then run the new release's `install.sh`. Uninstallation
removes the configuration and runtime cache as well as the installed program,
so back up any settings you want to keep and restore them after installation.

The service starts at boot and runs as root; its JSON cache is intentionally
world-readable at `/run/system-telemetry/metrics.json`. It can contain network
interface/addressing details, DNS servers, public IP results, and hardware
health information, so review enabled metrics on multi-user systems.

Install optional utilities for the telemetry you want to collect. In particular,
`lm-sensors` provides CPU/general sensor readings, `nvidia-ml-py` provides Python NVML bindings for NVIDIA GPU telemetry, and `nvme-cli` provides NVMe health data. NVIDIA telemetry requires the NVIDIA driver library `libnvidia-ml.so.1` and the `pynvml` Python module. The application does not invoke a distribution package manager, so installation remains distribution-independent.


## Configuration

The installer replaces the runtime configuration with the shipped default
on every installation. It does not inspect, back up, or migrate an existing
configuration. Save any custom settings separately before installing. The
configuration schemas are refreshed on each installation.


The runtime configuration is:

``` text
/etc/system-telemetry/telemetry-config.json
```

It has three top-level keys:

-   `version`: configuration format version; currently `4`.
-   `global`: scheduler, collector-wide settings, and configurable interval policies.
-   `jobs`: the configured job definitions.

### Global settings

The supplied configuration uses the following global settings. Optional
CPU and GPU sensor mappings are empty by default so the shipped configuration
does not assume motherboard-specific `lm-sensors` identifiers or LACT sensor
names. Add exact identifiers only after inspecting the sensors available on
the target machine:

| Setting | Current value | Meaning |
| --- | --- | --- |
| `scheduler_resolution_ms` | `1000` | How often the scheduler wakes to check due jobs and worker results |
| `config_reload_interval_ms` | `60000` | How often the configuration file is checked for changes |
| `worker_count` | `4` | Maximum number of concurrent collection workers |
| `interval_limits` | See below | User-configurable minimum and maximum intervals for static and dynamic jobs |
| `cache_path` | `/run/system-telemetry/metrics.json` | Output JSON cache |
| `lock_path` | `/run/system-telemetry/collector.lock` | Single-instance lock file |
| `nvme_device` | `/dev/nvme0` | Fallback NVMe controller passed to `nvme-cli` |
| `nvme_devices` | Auto-discovered | Optional explicit list of NVMe controller device paths |
| `nvme_sysfs_name` | `auto` | NVMe controller name used to locate the temperature sensor |
| `cpu_sensors` | `{}` | Optional exact lm-sensors identifiers for CPU temperature and voltage, plus a typed power-source definition |
| `gpu_sensors` | `{}` | Optional LACT sensor keys for GPU hotspot/VRAM temperatures and GPU core voltage |
| `memory_sensors` | `{}` | Optional exact lm-sensors identifier for RAM temperature |
| `lact_socket` | `/run/lactd.sock` | Optional LACT daemon Unix socket path |
| `lact_timeout_ms` | `250` | Timeout for each LACT socket request, from 50 to 5000 ms |
| `cpu_utilization_sample_ms` | `500` | Time between the two `/proc/stat` reads used for one utilization sample |
| `cpu_power_sample_ms` | `500` | Time between the two `sensors -j` reads used to calculate average power from an energy counter |
| `network_include_mac` | `false` | Include interface MAC addresses |
| `network_include_wifi_identity` | `false` | Include Wi-Fi SSID/BSSID |
| `network_include_ip_addresses` | `true` | Include local IP addresses |
| `vaapi_device` | `/dev/dri/renderD128` | VA-API DRM render node |

The scheduler settings have these accepted ranges:

| Setting | Accepted range |
| --- | --- |
| `scheduler_resolution_ms` | 25–5000 |
| `config_reload_interval_ms` | 500–3600000 |
| `worker_count` | 1–64 |
| `cpu_utilization_sample_ms` | 25–1000 |
| `cpu_power_sample_ms` | 25–1000 |

#### Job interval policies

`global.interval_limits` defines user-controlled interval bounds for the two
registered job classes. The shipped defaults are:

```json
"interval_limits": {
  "static":  {"min_ms": 300000, "max_ms": null},
  "dynamic": {"min_ms": 500, "max_ms": 60000}
}
```

All values are milliseconds. `max_ms: null` means there is no upper bound.
Both classes must be present when overriding the policy; each requires a
positive integer `min_ms` and either a positive integer `max_ms` greater than
or equal to the minimum, or `null`. These are policy defaults, not immutable
limits: adjust them to suit the machine and workload. For example, lowering
the static minimum permits more frequent hardware inventory refreshes, while
raising the dynamic maximum permits slower updates.

Each registered collector function declares its `static` or `dynamic` class
in `helpers/registry.py`. Every configured job's `interval_ms` is checked
against the policy for its function. All metrics returned by a job share that
job's interval. Configuration version 4 requires this policy section. The
installer always installs the shipped v4 default configuration; restore any
custom job and global settings from your own saved copy after installation.

The default static policy changes the shipped `gpu_static` and
`memory_static` intervals to 300 seconds. Users who want their previous
60-second cadence can lower `global.interval_limits.static.min_ms` to 60000
and set the corresponding job `interval_ms` values to `60000`.

The `cpu_sensors` object accepts only the optional aliases
`temperature`, `voltage`, and `power`. Temperature and voltage values are the
exact full identifiers shown by `sensors.readings`, including chip, label,
and input field. The `power` alias is an object containing an exact `sensor`
identifier, a `sensor-type` (`energy` or `wattage`), and its `unit`. Leave the
object empty to avoid running `sensors -j` from `cpu_dynamic`. No sensor names
are auto-detected or assumed.

The configuration schema also constrains string-valued paths and
hardware identifiers to non-empty strings. Configuration format version 4 is the current format. The installer always
replaces the runtime configuration with the shipped v4 defaults. Keep a
separate copy of custom settings if you want to carry them forward.

### Job settings

Each job has this structure:

``` json
{
  "enabled": true,
  "function": "cpu.collect_dynamic",
  "interval_ms": 5000,
  "timeout_ms": 2500
}
```

| Field | Required | Meaning |
|---|---|---|
| `enabled` | No | Boolean; defaults to `true` |
| `function` | Yes | Registered `module.function` name |
| `interval_ms` | Yes | Positive refresh interval in milliseconds, constrained by the configured policy for the job's static/dynamic class |
| `timeout_ms` | Yes | Maximum execution time, 50–120000 ms |

Job IDs must match:

``` text
^[a-z][a-z0-9_]{0,63}$
```

Function names must match the `module.function` form and must exist in
`FUNCTIONS`, `OUTPUTS`, and `INTERVAL_CLASSES` in `helpers/registry.py`.
Each configured job must use a unique function. The registry's interval class
is authoritative; it is not inferred from the configurable job ID.

### Current job schedule

| Job ID | Function | Class | Interval | Timeout |
|---|---|---|---:|---:|
| `cpu_static` | `cpu.collect_static` | Static | 600 s | 5 s |
| `cpu_dynamic` | `cpu.collect_dynamic` | Dynamic | 5 s | 2.5 s |
| `gpu_dynamic` | `gpu.collect_dynamic` | Dynamic | 5 s | 2.5 s |
| `gpu_static` | `gpu.collect_static` | Static | 600 s | 2.5 s |
| `memory_dynamic` | `memory.collect_dynamic` | Dynamic | 5 s | 0.5 s |
| `memory_static` | `memory.collect_static` | Static | 600 s | 0.5 s |
| `nvme_dynamic` | `nvme.collect_dynamic` | Dynamic | 30 s | 2.5 s |
| `nvme_static` | `nvme.collect_static` | Static | 600 s | 6 s |
| `graphics_static` | `graphics.collect_static` | Static | 600 s | 12 s |
| `network_inventory` | `network.collect_inventory` | Static | 600 s | 4 s |
| `network_counters` | `network.collect_counters` | Dynamic | 5 s | 2.5 s |
| `network_addressing` | `network.collect_addressing` | Dynamic | 30 s | 3 s |
| `network_wifi` | `network.collect_wifi` | Dynamic | 30 s | 3 s |
| `network_public_ip` | `network.collect_public_ip` | Static | 600 s | 8 s |
| `sensors_readings` | `sensors.collect_readings` | Dynamic | 5 s | 2.5 s |

Intervals are configured per job, not per individual metric. All metrics
returned by a function share that job's interval and timeout.

### Enabling and disabling jobs

To stop scheduling a job, set its `enabled` value to `false`:

``` json
"nvme_static": {
  "enabled": false,
  "function": "nvme.collect_static",
  "interval_ms": 600000,
  "timeout_ms": 6000
}
```

The job remains defined and registered but is not scheduled. Its last
cache entry is not automatically deleted. Since a disabled job is not
collecting, consumers should consider the metric's `collected_at` age as
well as its `stale` flag.

### Applying configuration changes

For job additions, removals, and job-level changes:

1.  Edit `telemetry-config.json`.
2.  Save the file.
3.  The scheduler detects the modification at the next configuration
    reload check.
4.  A valid configuration is loaded and jobs are rescheduled.
5.  A reload message appears in the journal.

Check logs:

``` fish
journalctl -u system-telemetry.service -f
```

If changing `worker_count`, `cache_path`, or `lock_path`, restart the
service instead:

``` fish
systemctl restart system-telemetry.service
```

Always validate significant edits before relying on them:

``` fish
python3 /usr/lib/system-telemetry/telemetry.py --check-config
```

------------------------------------------------------------------------

## Running and managing the service

The supplied unit is a **systemd system service**. It runs as root,
not as a system-wide root daemon.

### Common commands

| Action | Command |
|---|---|
| Start | `systemctl start system-telemetry.service` |
| Stop | `systemctl stop system-telemetry.service` |
| Restart | `systemctl restart system-telemetry.service` |
| Enable at boot | `systemctl enable system-telemetry.service` |
| Disable autostart | `systemctl disable system-telemetry.service` |
| Enable and start | `systemctl enable --now system-telemetry.service` |
| Stop and disable | `systemctl disable --now system-telemetry.service` |
| Status | `systemctl status system-telemetry.service` |
| Active state only | `systemctl is-active system-telemetry.service` |

### Logs

Show recent logs:

``` fish
journalctl -u system-telemetry.service -n 50 --no-pager
```

Follow logs live:

``` fish
journalctl -u system-telemetry.service -f
```

The service logs startup validation, worker-pool initialization,
configuration reloads, failed jobs, timeouts, rejected results, and
shutdown.

### Run manually for debugging

Stop the service first so the service and manual process do not compete
for the same lock:

``` fish
systemctl stop system-telemetry.service
```

Run the collector in the foreground:

``` fish
sudo python3 /usr/lib/system-telemetry/telemetry.py
```

Stop it with `Ctrl+C`. Then return to service operation:

``` fish
systemctl start system-telemetry.service
```

A second instance using the same lock path exits rather than running
concurrently.

### Boot lifetime

The system service starts at boot and continues running independently of
user login sessions. No lingering configuration is required.

------------------------------------------------------------------------

## Telemetry metrics

The current registry declares **98 possible metric outputs across 15 jobs**. Optional CPU sensor metrics are published only when explicitly configured. Values may be scalar, `null`, or structured JSON objects/lists depending on the metric.

### CPU

CPU telemetry is split into two jobs, following the same static/dynamic
convention used by GPU telemetry.

**Static CPU information — `cpu_static` (600 s)**

| Metric ID | Unit | Description | Collection method |
|---|---|---|---|
| `cpu.name` | text | CPU model/name when exposed by the operating system | `/proc/cpuinfo` |
| `cpu.vendor` | text | CPU vendor identifier when available | `/proc/cpuinfo` |
| `cpu.architecture` | text | Machine architecture | Python platform information |
| `cpu.logical_cores` | count | Number of logical processors | `/proc/cpuinfo`, with sysfs fallback |
| `cpu.physical_cores` | count | Number of unique physical-core identifiers when available | `/proc/cpuinfo` |
| `cpu.sockets` | count | Number of CPU packages/sockets when identifiable | `/proc/cpuinfo` |
| `cpu.family` | text | CPU family identifier when available | `/proc/cpuinfo` |
| `cpu.model` | text | CPU model identifier when available | `/proc/cpuinfo` |
| `cpu.stepping` | text | CPU stepping identifier when available | `/proc/cpuinfo` |
| `cpu.microcode` | text | Microcode revision when exposed | `/proc/cpuinfo` |
| `cpu.cache_l1_bytes` | bytes | Aggregate unique L1 cache capacity | Linux CPU cache topology in sysfs |
| `cpu.cache_l2_bytes` | bytes | Aggregate unique L2 cache capacity | Linux CPU cache topology in sysfs |
| `cpu.cache_l3_bytes` | bytes | Aggregate unique L3 cache capacity | Linux CPU cache topology in sysfs |
| `cpu.frequency_min_mhz` | MHz | Lowest reported CPU frequency limit | cpufreq sysfs policies |
| `cpu.frequency_max_mhz` | MHz | Highest reported CPU frequency limit | cpufreq sysfs policies |

Cache instances shared by multiple logical CPUs are counted once using
their topology identifiers. Cache levels absent from the system are
reported as zero bytes. Frequency limits are `null` when the kernel does
not expose them.

**Dynamic CPU information — `cpu_dynamic` (5 s)**

| Metric ID | Unit | Description | Collection method |
|---|---|---|---|
| `cpu.utilization_pct` | % | Aggregate system-wide CPU utilization | Difference between `/proc/stat` counter samples |
| `cpu.frequency_mhz` | MHz | Mean current frequency across readable cpufreq policies | cpufreq sysfs |
| `cpu.temperature_c` | °C | Optional configured CPU temperature sensor | Exact configured `sensors -j` identifier |
| `cpu.voltage_v` | V | Optional configured CPU voltage sensor | Exact configured `sensors -j` identifier |
| `cpu.power_w` | W | Optional configured CPU power source, normalized to watts | Direct unit conversion for wattage sensors; energy delta divided by elapsed time for energy counters |
| `cpu.sensor_status` | json | Configured sensor identifiers and per-sensor availability/errors | CPU dynamic collector |

The temperature, voltage, and power metrics are optional. They are
omitted from the cache unless the corresponding sensor is explicitly
configured. The collector does not guess chip names, labels, or sensor
priorities. If a configured sensor is unavailable, its metric is
published as `null` and the reason is available in `cpu.sensor_status`.
The absence or failure of an optional sensor does not prevent CPU
utilization and frequency from being published.

For power, `sensor-type` controls interpretation:

- `wattage`: the sensor already reports power; `unit` is converted directly
to watts.
- `energy`: the sensor reports a cumulative energy counter. During each
  `cpu_dynamic` execution, the collector reads the counter, waits for
  `cpu_power_sample_ms`, and reads it again. It calculates average power from
  that pair using the actual monotonic elapsed time. A valid pair produces a
  value immediately; no baseline is carried between scheduler executions.
  Counter decreases, missing readings, and invalid intervals produce a null
  power value for that collection. For successful energy samples,
  `cpu.sensor_status.power.sample_interval_ms` reports the actual measured
  interval.

Supported energy units are `uJ`, `mJ`, `J`, `kJ`, `Wh`, and `kWh`.
Supported wattage units are `uW`, `mW`, `W`, and `kW`. Unit symbols are
case-sensitive. The configured unit must match the numeric unit returned by
`sensors -j`; the collector cannot infer or verify a sensor's physical unit.
All published `cpu.power_w` values are normalized to watts.

The `cpu_utilization_sample_ms` setting controls the time between the
two `/proc/stat` samples (500 ms by default). The independent
`cpu_power_sample_ms` setting controls the delay between the two energy-counter
snapshots used for one average-power calculation (also 500 ms by default).
These are measurement windows inside a `cpu_dynamic` execution, not scheduler
publication intervals: `jobs.cpu_dynamic.interval_ms` still controls how often
the resulting CPU metrics are published. Instantaneous wattage sensors are
read once and do not use `cpu_power_sample_ms`. The utilization sampler and
sensor sampler run concurrently in lightweight threads, so their measurement
windows overlap; execution time is governed by the longer window plus
sensor-command execution time, rather than the sum of both windows.
`cpu_dynamic.timeout_ms` must allow for the longer measurement window plus
sensor-command execution time. Utilization is system-wide, not a per-core
breakdown.

**Configuring CPU sensors**

First inspect the generic sensor catalogue:

```sh
jq -r '.metrics["sensors.readings"].value | keys[]' \
  /run/system-telemetry/metrics.json
```

Copy the exact identifier into `global.cpu_sensors`. For example:

```json
{
  "global": {
    "cpu_sensors": {
      "temperature": "chip-name.label-name.temp1_input",
      "voltage": "chip-name.label-name.in0_input",
      "power": {
        "sensor": "chip-name.label-name.energy1_input",
        "sensor-type": "energy",
        "unit": "J"
      }
    }
  }
}
```

The identifiers above are placeholders. Chip names, labels, and field
names vary by hardware; use the exact strings reported by your own
`sensors.readings` cache. Temperature and voltage are normalized by
`lm-sensors` to °C and V. For power, select `sensor-type` and specify the
source unit explicitly. An energy counter such as `energy*_input` must use
`sensor-type: "energy"`; an instantaneous power source must use
`sensor-type: "wattage"`. Both produce `cpu.power_w` in watts.

When CPU sensors are configured, `cpu_dynamic` invokes `sensors -j` to
obtain those readings. It takes one snapshot for temperature, voltage, and
instantaneous wattage sensors; an energy-based power source requires two
snapshots separated by `cpu_power_sample_ms`. Sensor sampling runs in parallel
with CPU utilization sampling using a lightweight thread; no extra helper
process is spawned for the sampling coordination. The existing `sensors -j`
command remains the source of configured sensor readings. The independent
`sensors_readings` job also invokes `sensors -j` and exposes all numeric input
readings.
Users who do not need the generic catalogue can set
`jobs.sensors_readings.enabled` to `false` to avoid that separate
collection. CPU sensor collection remains active for configured metrics.

### GPU telemetry (NVML and sysfs)

NVIDIA GPU telemetry is queried directly through NVML using `pynvml`. Device
identity and PCI topology are supplemented with Linux sysfs. The collector
never invokes `nvidia-smi`. NVML is initialized once per collector process and
the shared backend coordinates initialization across collection workers.
Unsupported metrics are null; no values are inferred from GPU model names.

For hotspot, NVML is tried first; LACT is an optional, read-only fallback for
explicitly configured hotspot and VRAM temperature sensors when NVML/sysfs
cannot provide them. It communicates
with `/run/lactd.sock` using only the `list_devices` and `device_stats` API
commands. It does not call `device_info`, query static device/API information,
change GPU settings, or require `lactd` as a service dependency. If LACT is not
installed/running, the socket is inaccessible, or a configured key is absent,
only that optional temperature remains null; NVML metrics continue normally.

| Metric ID | Unit | Description | Job / interval |
|---|---|---|---|
| `gpu.temperature_c` | °C | GPU edge temperature | `gpu_dynamic` / 5 s |
| `gpu.hotspot_temperature_c` | °C | Optional configured GPU hotspot temperature | `gpu_dynamic` / 5 s |
| `gpu.memory_temperature_c` | °C | VRAM temperature when NVML, sysfs, or configured LACT sensor exposes it | `gpu_dynamic` / 5 s |
| `gpu.voltage_v` | V | Optional NVIDIA GPU core voltage from LACT (LACT reports mV; collector converts to V) | `gpu_dynamic` / 5 s |
| `gpu.sensor_status` | json | Configured temperature/voltage keys, selected source, availability and errors | `gpu_dynamic` / 5 s |
| `gpu.utilization_pct` | % | GPU utilization | `gpu_dynamic` / 5 s |
| `gpu.memory_utilization_pct` | % | Percentage of the sample period during which global device memory was being read or written | `gpu_dynamic` / 5 s |
| `gpu.vram_used_mib` | MiB | Used VRAM | `gpu_dynamic` / 5 s |
| `gpu.vram_reserved_mib` | MiB | VRAM reserved for driver/firmware use (NVML v2; null when unavailable) | `gpu_dynamic` / 5 s |
| `gpu.vram_free_mib` | MiB | Free VRAM | `gpu_dynamic` / 5 s |

When the native NVML v2 memory API is available, `gpu.vram_used_mib`
reports the API's allocated-memory `used` field and
`gpu.vram_reserved_mib` reports the system-reserved amount separately. These
values are not combined in either metric. If the driver does not expose NVML
v2, the collector falls back to the legacy memory API; in that case
`gpu.vram_reserved_mib` is null and the legacy `used` field follows the
legacy API's combined reserved-plus-allocated accounting.
| `gpu.core_clock_mhz` | MHz | Graphics clock | `gpu_dynamic` / 5 s |
| `gpu.sm_clock_mhz` | MHz | Streaming-multiprocessor clock | `gpu_dynamic` / 5 s |
| `gpu.memory_clock_mhz` | MHz | Memory clock | `gpu_dynamic` / 5 s |
| `gpu.video_clock_mhz` | MHz | Video clock | `gpu_dynamic` / 5 s |
| `gpu.power_w` | W | NVML board power usage; on Ada this is averaged over approximately one second | `gpu_dynamic` / 5 s |
| `gpu.energy_j` | J | Cumulative NVML energy counter, converted from mJ; resets with driver reload | `gpu_dynamic` / 5 s |
| `gpu.power_limit_w` | W | Enforced power limit | `gpu_dynamic` / 5 s |
| `gpu.fan_speed_pct` | % | NVML fan speed percentage | `gpu_dynamic` / 5 s |
| `gpu.fan_speed_rpm` | RPM | Fan RPM from NVML RPM API, with hwmon fallback when exposed | `gpu_dynamic` / 5 s |
| `gpu.performance_state` | index | NVML performance state | `gpu_dynamic` / 5 s |
| `gpu.encoder_utilization_pct` | % | NVENC utilization | `gpu_dynamic` / 5 s |
| `gpu.decoder_utilization_pct` | % | NVDEC utilization | `gpu_dynamic` / 5 s |
| `gpu.pcie_rx_kb_s` | kB/s | PCIe receive throughput | `gpu_dynamic` / 5 s |
| `gpu.pcie_tx_kb_s` | kB/s | PCIe transmit throughput | `gpu_dynamic` / 5 s |
| `gpu.pcie_generation_current` | generation | Current PCIe link generation | `gpu_dynamic` / 5 s |
| `gpu.pcie_width_current` | lanes | Current PCIe link width | `gpu_dynamic` / 5 s |
| `gpu.throttle_reasons` | json | Active NVML clock-throttle reason flags | `gpu_dynamic` / 5 s |
| `gpu.sensors` | json | Supplementary GPU hwmon temperature and fan readings with kernel labels | `gpu_dynamic` / 5 s |
| `gpu.name` | text | GPU model name | `gpu_static` / 60 s |
| `gpu.uuid` | text | Stable NVML GPU UUID | `gpu_static` / 60 s |
| `gpu.pci_bus_id` | text | PCI bus address | `gpu_static` / 60 s |
| `gpu.driver_version` | text | NVIDIA driver version | `gpu_static` / 60 s |
| `gpu.architecture` | text | NVML architecture enum when supported | `gpu_static` / 60 s |
| `gpu.vbios_version` | text | GPU VBIOS version | `gpu_static` / 60 s |
| `gpu.vram_total_mib` | MiB | Total VRAM | `gpu_static` / 60 s |
| `gpu.power_limit_min_w` | W | Minimum supported power limit | `gpu_static` / 60 s |
| `gpu.power_limit_max_w` | W | Maximum supported power limit | `gpu_static` / 60 s |
| `gpu.power_limit_default_w` | W | Default power limit | `gpu_static` / 60 s |
| `gpu.pcie` | json | PCI IDs, kernel driver, NUMA node and maximum PCIe link capability | `gpu_static` / 60 s |

NVML function availability depends on the GPU, driver and firmware. A function
may exist in the Python binding but return an NVML unsupported/not-supported
error for a particular device. The collector treats such a value as unavailable
and continues collecting other metrics. Power-limit constraints and encoder/
decoder utilization first use the Python binding and fall back to the equivalent
native NVML C API when the binding call is unavailable or fails. The collector
does not spawn `nvidia-smi` for these metrics. The cumulative energy counter is
not a session energy measurement; it is the driver-provided total energy counter.

**Configuring optional GPU temperature fallbacks**

Inspect the LACT temperature keys for the GPU's PCI address without invoking
its static `device_info` command:

```sh
sudo python3 /usr/lib/system-telemetry/tools/test_lact.py \
  --pci-bus-id 0000:01:00.0 --pretty
```

Copy the exact keys from `device_stats_temperature_keys` into
`global.gpu_sensors`. For example:

```json
{
  "global": {
    "gpu_sensors": {
      "hotspot": "GPU Hotspot",
      "memory": "VRAM",
      "voltage": "gpu"
    },
    "lact_socket": "/run/lactd.sock",
    "lact_timeout_ms": 250
  }
}
```

The temperature keys above match the tested RTX 4070 response; other GPUs and
LACT versions may expose different names. The optional `voltage` entry enables
LACT's `device_stats.voltage.gpu` reading, reported by LACT in millivolts and
converted to volts by System Telemetry. Leave it unset if GPU voltage is not
needed. `gpu.power_w` and `gpu.energy_j` are already collected directly through
NVML, so no additional LACT power query or energy-sampling delay is needed.
Leave `gpu_sensors` empty to avoid any LACT socket access. NVML/sysfs remain the
primary temperature sources; LACT is queried only for configured readings that
are otherwise unavailable, plus voltage when explicitly enabled.
`gpu.sensor_status` records each configured key, availability, selected source
(`nvml`, `sysfs`, or `lact`), and any error. The LACT daemon is optional and is
not started, enabled, or made a systemd dependency by System Telemetry.

### Graphics and video capabilities (`graphics_static`)

The single `graphics_static` job collects graphics API versions, VA-API
capabilities and FFmpeg codec inventories. GPU identity and PCIe hardware
inventory are owned by `gpu_static`. The graphics collector reads the primary
GPU PCI address internally only to associate the OpenGL context with the
correct device. Vulkan, OpenGL and OpenCL are queried directly through their shared libraries using
`ctypes`; the collector does not invoke `vulkaninfo`, `glxinfo` or `clinfo`.
VA-API and FFmpeg capability inventories continue to use `vainfo` and `ffmpeg`.

| Metric ID | Unit | Contents |
|---|---|---|
| `graphics.vulkan` | json | Vulkan loader version and enumerated physical-device names, IDs and API versions |
| `graphics.opengl` | json | OpenGL version, vendor, renderer and EGL device identity from a headless context |
| `graphics.opencl` | json | OpenCL platform and device names, vendors, versions, types and global memory |
| `graphics.collection_timings_ms` | json | Per-subsystem and total execution durations for the graphics inventory |
| `graphics.video.vaapi` | json | VA-API driver and supported profile/entrypoint pairs |
| `graphics.video.ffmpeg` | json | FFmpeg encoders and decoders compiled into the installed build (not runtime-tested) |

The Vulkan inventory distinguishes the loader's supported instance version
from each enumerated physical device's API version. OpenCL reports platform
and device properties. OpenGL is queried through a headless EGL device context;
when the DRM device path can be mapped to PCI sysfs, the collector matches it
to the primary NVIDIA GPU. FFmpeg's encoder/decoder list describes the installed
build and is not proof that a particular codec will initialize or use hardware
acceleration. VA-API describes the active VA driver path and is not a complete
NVENC/NVDEC capability list.

### Network

Network telemetry is interface-agnostic. Interface names and counts are
read from sysfs at runtime; no interface such as `enp12s0` or `wlan0` is
hard-coded. Interface inventory refreshes every five minutes, counters
every five seconds, addressing every 30 seconds, Wi-Fi every 30 seconds, and
public IP every five minutes.

| Metric ID | Unit | Contents |
|---|---|---|
| `network.interfaces` | json | Interface name/type/index/state, MTU, speed, duplex, driver, PCI IDs and PCI product name when available |
| `network.interface_counters` | json | Per-interface RX/TX bytes, packets, errors, drops, and byte-per-second rates |
| `network.addressing` | json | Interface IPv4/IPv6 addresses, default IPv4/IPv6 routes, and DNS servers |
| `network.wifi` | json | Wi-Fi interface type, connection state, frequency, signal, and TX bitrate |
| `network.public_ipv4` | text | Public IPv4 address reported by `api.ipify.org` |
| `network.public_ipv6` | text | Public IPv6 address reported by `api6.ipify.org` |

Traffic rates are calculated from the difference between consecutive
counter snapshots and the timestamp of the previous committed snapshot.
The first sample after startup, interface recreation, or counter reset
therefore has a `null` rate. Counter totals remain available.

Privacy-related fields are configurable. By default, MAC addresses and
Wi-Fi SSID/BSSID are omitted; local IP addresses are included. Set
`network_include_mac` or `network_include_wifi_identity` to `true` only
if you want those identifiers in the cache. Set
`network_include_ip_addresses` to `false` to omit local interface IPs.
Public IP collection is a separate job and can be disabled independently.

### Memory

The memory collector separates slowly changing physical RAM capacity from
runtime memory activity. `memory_static` reports physical RAM capacity;
`memory_dynamic` reports RAM, swap, optional memory pressure (PSI), and any
active zram devices. All dynamic memory metrics share the configured
`memory_dynamic` interval.

Optional RAM temperature is read by `memory.collect_dynamic` through
`lm-sensors`. Configure the exact flattened identifier from `sensors -j` in
`global.memory_sensors.temperature`; the collector does not guess DIMM or
chip names. For example:

```json
"memory_sensors": {
  "temperature": "spd5118-i2c-6-50.temp1.temp1_input"
}
```

Leave `memory_sensors` empty to avoid an additional `sensors -j` call. When
configured, `memory.ram.temperature_c` contains the reading and
`memory.sensor_status` reports the selected identifier, availability and any
error. Sensor identifiers can vary across systems and boots, so use the exact
identifier reported by the local `sensors -j` output.

| Metric ID | Unit | Description | Collection method | Job / interval |
|---|---|---|---|---|
| `memory.ram.total_mib` | MiB | Total physical RAM | `/proc/meminfo` (`MemTotal`) | `memory_static` / 600 s |
| `memory.ram.used_mib` | MiB | RAM used, calculated as `MemTotal - MemAvailable` | `/proc/meminfo` | `memory_dynamic` / 5 s |
| `memory.ram.available_mib` | MiB | Kernel estimate of memory available to new workloads (`MemAvailable`) | `/proc/meminfo` | `memory_dynamic` / 5 s |
| `memory.ram.utilization_pct` | % | `(MemTotal - MemAvailable) / MemTotal * 100` | `/proc/meminfo` | `memory_dynamic` / 5 s |
| `memory.ram.free_mib` | MiB | Completely unused RAM (`MemFree`) | `/proc/meminfo` | `memory_dynamic` / 5 s |
| `memory.ram.cached_mib` | MiB | Page cache (`Cached`) | `/proc/meminfo` | `memory_dynamic` / 5 s |
| `memory.ram.buffers_mib` | MiB | Buffer memory (`Buffers`) | `/proc/meminfo` | `memory_dynamic` / 5 s |
| `memory.ram.shared_mib` | MiB | Shared memory (`Shmem`) | `/proc/meminfo` | `memory_dynamic` / 5 s |
| `memory.ram.slab_mib` | MiB | Kernel slab allocation (`Slab`) | `/proc/meminfo` | `memory_dynamic` / 5 s |
| `memory.ram.slab_reclaimable_mib` | MiB | Reclaimable slab (`SReclaimable`) | `/proc/meminfo` | `memory_dynamic` / 5 s |
| `memory.ram.slab_unreclaimable_mib` | MiB | Unreclaimable slab (`SUnreclaim`) | `/proc/meminfo` | `memory_dynamic` / 5 s |
| `memory.ram.active_mib` | MiB | Active memory (`Active`) | `/proc/meminfo` | `memory_dynamic` / 5 s |
| `memory.ram.inactive_mib` | MiB | Inactive memory (`Inactive`) | `/proc/meminfo` | `memory_dynamic` / 5 s |
| `memory.ram.dirty_mib` | MiB | Memory waiting to be written to storage (`Dirty`) | `/proc/meminfo` | `memory_dynamic` / 5 s |
| `memory.ram.writeback_mib` | MiB | Memory currently being written to storage (`Writeback`) | `/proc/meminfo` | `memory_dynamic` / 5 s |
| `memory.ram.temperature_c` | °C | Optional RAM temperature from the exact configured lm-sensors identifier | `sensors -j` | `memory_dynamic` / 5 s |
| `memory.sensor_status` | json | Configured RAM sensor identifier, availability and collection errors | `sensors -j` | `memory_dynamic` / 5 s |
| `memory.swap.total_mib` | MiB | Total configured swap capacity (`SwapTotal`) | `/proc/meminfo` | `memory_dynamic` / 5 s |
| `memory.swap.used_mib` | MiB | Swap used, calculated as `SwapTotal - SwapFree` | `/proc/meminfo` | `memory_dynamic` / 5 s |
| `memory.swap.free_mib` | MiB | Unused swap (`SwapFree`) | `/proc/meminfo` | `memory_dynamic` / 5 s |
| `memory.swap.utilization_pct` | % | `SwapTotal - SwapFree`, divided by `SwapTotal` | `/proc/meminfo` | `memory_dynamic` / 5 s |
| `memory.pressure.some_avg10_pct` | % | Memory-stall percentage over the last 10 seconds (`some`) | `/proc/pressure/memory` | `memory_dynamic` / 5 s; optional |
| `memory.pressure.some_avg60_pct` | % | Memory-stall percentage over the last 60 seconds (`some`) | `/proc/pressure/memory` | `memory_dynamic` / 5 s; optional |
| `memory.pressure.some_avg300_pct` | % | Memory-stall percentage over the last 300 seconds (`some`) | `/proc/pressure/memory` | `memory_dynamic` / 5 s; optional |
| `memory.pressure.some_total_us` | us | Cumulative time tasks were stalled on memory (`some`) | `/proc/pressure/memory` | `memory_dynamic` / 5 s; optional |
| `memory.pressure.full_avg10_pct` | % | Full memory-stall percentage over the last 10 seconds | `/proc/pressure/memory` | `memory_dynamic` / 5 s; optional |
| `memory.pressure.full_avg60_pct` | % | Full memory-stall percentage over the last 60 seconds | `/proc/pressure/memory` | `memory_dynamic` / 5 s; optional |
| `memory.pressure.full_avg300_pct` | % | Full memory-stall percentage over the last 300 seconds | `/proc/pressure/memory` | `memory_dynamic` / 5 s; optional |
| `memory.pressure.full_total_us` | us | Cumulative time all non-idle tasks were simultaneously stalled on memory (`full`) | `/proc/pressure/memory` | `memory_dynamic` / 5 s; optional |
| `memory.zram.zramN.disksize_mib` | MiB | Configured logical capacity of a zram device | `/sys/block/zramN/disksize` | `memory_dynamic` / 5 s; per-device, optional |
| `memory.zram.zramN.memory_limit_mib` | MiB | Configured physical-memory limit; zero means no explicit limit | `/sys/block/zramN/mm_stat` | `memory_dynamic` / 5 s; per-device, optional |
| `memory.zram.zramN.original_mib` | MiB | Uncompressed data size stored in zram | `/sys/block/zramN/mm_stat` | `memory_dynamic` / 5 s; per-device, optional |
| `memory.zram.zramN.compressed_mib` | MiB | Compressed data size stored in zram | `/sys/block/zramN/mm_stat` | `memory_dynamic` / 5 s; per-device, optional |
| `memory.zram.zramN.memory_used_mib` | MiB | Physical memory consumed by zram | `/sys/block/zramN/mm_stat` | `memory_dynamic` / 5 s; per-device, optional |
| `memory.zram.zramN.compression_ratio` | ratio | `original / compressed`; null when compressed size is zero | `/sys/block/zramN/mm_stat` | `memory_dynamic` / 5 s; per-device, optional |
| `memory.zram.zramN.memory_efficiency_pct` | % | `original / memory_used * 100`; can exceed 100%; null when memory use is zero | `/sys/block/zramN/mm_stat` | `memory_dynamic` / 5 s; per-device, optional |

`/proc/meminfo` reports most quantities in kB; the collector converts them
to MiB. `MemAvailable` is the kernel's estimate of memory available to new
workloads and is intentionally used for the used-RAM calculation instead of
reconstructing availability from `MemFree` and cache fields.

The RAM breakdown fields (free, cached, buffers, shared, slab, active,
inactive, dirty and writeback) describe overlapping kernel accounting views.
They must not be added together to reconstruct used or total RAM. Swap
capacity is dynamic because swap devices/files can be enabled or disabled
while the service is running. If swap capacity is zero, utilization is null.

PSI metrics are omitted when `/proc/pressure/memory` or a pressure class is
unavailable. PSI `avg10`, `avg60` and `avg300` are percentages; `total` is a
cumulative microsecond counter. Per-device zram metrics are discovered from
numeric `zramN` sysfs devices and omitted when unavailable. The compression
ratio compares the original and compressed data sizes; memory efficiency
compares original data size with actual physical memory consumed. VM activity
counters (page-in/page-out and swap-in/swap-out activity) are intentionally
not collected by this job.

### NVMe storage

| Metric ID | Unit | Description | Collection method | Job / interval |
|---|---|---|---|---|

| `disk.model` | — | NVMe controller model/part number | NVMe sysfs (`model`) | `nvme_static` / 600 s |
| `disk.capacity` | GiB | Total active namespace storage capacity | Sum of NVMe namespace sysfs (`size` in 512-byte sectors) converted to GiB | `nvme_static` / 600 s |
| `disk.temperature_c` | °C | NVMe composite temperature | NVMe hwmon sysfs (`temp1_input`) when available; otherwise the SMART composite temperature | `nvme_dynamic` / 30 s |
| `disk.endurance_used_pct` | % | NVMe percentage of rated endurance used (`percentage_used`) | `nvme-cli` NVMe SMART health log | `nvme_static` / 600 s |
| `disk.endurance_remaining_pct` | % | `max(0, 100 - percentage_used)` | Derived from NVMe SMART health log | `nvme_static` / 600 s |
| `disk.total_reads_tb` | TB | Lifetime host data units read, converted to decimal TB | `data_units_read` from NVMe SMART health log | `nvme_static` / 600 s |
| `disk.total_writes_tb` | TB | Lifetime host data units written, converted to decimal TB | `data_units_written` from NVMe SMART health log | `nvme_static` / 600 s |
| `disk.reads_since_boot_gib` | GiB | Host data read since the first successful sample this boot | Difference in `data_units_read` from a boot-ID-scoped baseline | `nvme_dynamic` / 30 s |
| `disk.writes_since_boot_gib` | GiB | Host data written since the first successful sample this boot | Difference in `data_units_written` from a boot-ID-scoped baseline | `nvme_dynamic` / 30 s |
| `disk.available_spare_pct` | % | Available spare capacity relative to the device threshold | `avail_spare` / `available_spare` from NVMe SMART health log | `nvme_static` / 600 s |
| `disk.spare_threshold_pct` | % | Available-spare threshold below which the device may report a critical warning | `spare_thresh` / `available_spare_threshold` from NVMe SMART health log | `nvme_static` / 600 s |
| `disk.critical_warning` | bitfield | NVMe SMART critical-warning bitfield | `critical_warning` from NVMe SMART health log | `nvme_static` / 600 s |
| `disk.power_cycles` | count | Number of power cycles | `power_cycles` from NVMe SMART health log | `nvme_static` / 600 s |
| `disk.power_on_hours` | hours | Cumulative power-on hours | `power_on_hours` from NVMe SMART health log | `nvme_static` / 600 s |
| `disk.unsafe_shutdowns` | count | Number of unsafe shutdowns | `unsafe_shutdowns` from NVMe SMART health log | `nvme_static` / 600 s |
| `disk.media_errors` | count | Number of media/data-integrity errors | `media_errors` from NVMe SMART health log | `nvme_static` / 600 s |
| `disk.error_log_entries` | count | Number of entries in the NVMe error information log | `num_err_log_entries` from NVMe SMART health log | `nvme_static` / 600 s |
| `disk.controller_busy_minutes` | minutes | Controller busy time | `ctrl_busy_time` / `controller_busy_time` from NVMe SMART health log | `nvme_static` / 600 s |
| `disk.warning_temperature_time_min` | minutes | Time spent above the warning temperature threshold | `warning_temp_time` from NVMe SMART health log | `nvme_static` / 600 s |
| `disk.critical_temperature_time_min` | minutes | Time spent above the critical composite temperature threshold | `critical_comp_time` from NVMe SMART health log | `nvme_static` / 600 s |
`nvme-cli` JSON output for each discovered controller | `nvme_static` / 600 s |


NVMe read/write data units are converted using 512,000 bytes per data
unit and 1,000,000,000,000 bytes per TB. These are decimal TB, not TiB.

Additional health metrics expose available spare, spare threshold, critical
warning bitfield, power cycles, power-on hours, unsafe shutdowns, media errors,
error-log entries, controller busy time, and warning/critical temperature time.
The `disk.controllers` JSON metric preserves the complete JSON SMART log for
each discovered controller, plus per-device collection errors. Device discovery
uses `/sys/class/nvme`; configure `global.nvme_devices` to override it.


The `nvme_dynamic` job reads the SMART log every 30 seconds to update
temperature and since-boot I/O totals in one controller query. The
`nvme_static` job refreshes the remaining health and lifetime metrics every
ten minutes.

Since-boot I/O baselines are stored in
`/var/lib/system-telemetry/nvme-baseline.json` and keyed by the kernel boot ID
and controller device path. They survive service restarts and are reset on
the next boot. A controller first discovered after boot starts counting from
its first successful sample. The counters therefore measure activity since
the first successful observation of each controller during the current boot,
not necessarily from the exact instant the kernel started.

------------------------------------------------------------------------

## Reading the cache

The cache is the public interface of System Telemetry:

``` text
/run/system-telemetry/metrics.json
```

Consumers should read this file. They should not invoke `sensors`,
NVML, or `nvme-cli` independently just to obtain values already
exposed by the collector.

### Read one metric's value

Examples using `jq`:

``` fish
# CPU temperature
jq -r '.metrics["cpu.temperature_c"].value' \
    /run/system-telemetry/metrics.json

# CPU utilization
jq -r '.metrics["cpu.utilization_pct"].value' \
    /run/system-telemetry/metrics.json

# GPU temperature
jq -r '.metrics["gpu.temperature_c"].value' \
    /run/system-telemetry/metrics.json

# GPU VRAM used
jq -r '.metrics["gpu.vram_used_mib"].value' \
    /run/system-telemetry/metrics.json

# RAM available
jq -r '.metrics["memory.ram.available_mib"].value' \
    /run/system-telemetry/metrics.json

# NVMe temperature
jq -r '.metrics["disk.temperature_c"].value' \
    /run/system-telemetry/metrics.json
```

Replace the metric ID with any identifier from the metric catalogue to
read another metric.

### Read a complete metric record

``` fish
jq '.metrics["gpu.temperature_c"]' \
    /run/system-telemetry/metrics.json
```

A record contains the value, unit, source job, freshness/error state,
and collection metadata. A successful record looks like:

``` json
{
  "value": 42.5,
  "unit": "°C",
  "collected_at": "2026-11-24T23:20:12.345+05:30",
  "timestamp_epoch": 1795542612.345,
  "configured_interval_ms": 5000,
  "queue_wait_ms": 0.4,
  "execution_duration_ms": 18.2,
  "collection_duration_ms": 18.2,
  "source": "gpu_dynamic",
  "stale": false,
  "error": null
}
```

The timestamp above is illustrative; actual values are written by the
collector.

### Read all metrics in a domain

``` fish
# All CPU metrics
jq '.metrics | with_entries(select(.key | startswith("cpu.")))' \
    /run/system-telemetry/metrics.json

# All GPU metrics
jq '.metrics | with_entries(select(.key | startswith("gpu.")))' \
    /run/system-telemetry/metrics.json

# All memory metrics
jq '.metrics | with_entries(select(.key | startswith("memory.")))' \
    /run/system-telemetry/metrics.json

# All storage metrics
jq '.metrics | with_entries(select(.key | startswith("disk.")))' \
    /run/system-telemetry/metrics.json
```

### Read value and unit together

``` fish
jq -r '
  .metrics["gpu.temperature_c"]
  | "\(.value) \(.unit)"
' /run/system-telemetry/metrics.json
```

### Check freshness and errors

A consumer should not treat every cached value as current. Check at
least:

-   `stale`: `false` means the last collection succeeded; `true` means
    the latest attempt failed or timed out.
-   `error`: `null` means no recorded collection error; otherwise it
    contains an error description.
-   `collected_at`: timestamp of the last successful collection.
-   `last_attempt_at`: timestamp of the latest failed attempt, when
    present.

Example:

``` fish
jq '
  .metrics["disk.temperature_c"]
  | {
      value,
      unit,
      stale,
      error,
      collected_at,
      last_attempt_at
    }
' /run/system-telemetry/metrics.json
```

A failed collection preserves the last known value, marks the metric
stale, and records the error. This allows consumers to display the last
reading while indicating that it is not fresh.

A disabled job is not run, and disabling it does not automatically
delete or mark its previous cache entry stale. Consumers that need
strict freshness should also compare `collected_at` with the current
time and the expected interval.

### Read collector metadata

``` fish
jq '.collector' /run/system-telemetry/metrics.json
```

The collector object identifies the collector name/version, process ID,
hostname, startup time, configuration path, and most recent cache update
time.

### Read values from Python

``` python
import json
from pathlib import Path

cache_path = Path("/run/system-telemetry/metrics.json")

with cache_path.open(encoding="utf-8") as f:
    cache = json.load(f)

metric = cache["metrics"]["gpu.temperature_c"]

if metric["value"] is not None and not metric["stale"] and metric["error"] is None:
    print(f'GPU temperature: {metric["value"]} {metric["unit"]}')
else:
    print("GPU temperature is unavailable or stale:", metric["error"])
```

For a reusable consumer, put cache loading and freshness checks in one
small helper rather than duplicating parsing logic throughout the
application.

### Read all metric values compactly

``` fish
jq -r '
  .metrics
  | to_entries[]
  | "\(.key): \(.value.value) \(.value.unit) [stale=\(.value.stale)]"
' /run/system-telemetry/metrics.json
```

### Cache-reading considerations

-   Open and parse the file on each refresh rather than holding an old
    in-memory copy indefinitely.
-   Handle a missing file during first startup.
-   Handle missing metric IDs; a job may not have completed its first
    run yet.
-   Handle `null` values, especially for hardware fields reported as
    unsupported.
-   Check `stale`, `error`, and `collected_at`.
-   Do not modify the cache. It is owned by the collector.
-   The collector uses atomic replacement, so readers should open the
    path normally and parse the resulting complete JSON document.

------------------------------------------------------------------------

## Cache format and reliability

The cache is compact JSON (no pretty-print whitespace) and is replaced atomically.
All completed collector results and timeout/failure updates observed during one
scheduler iteration are committed in a single write when the cache is dirty.
The implementation intentionally omits `fsync`; the cache is ephemeral runtime
state and is regenerated after reboot. The runtime directory is `/run/system-telemetry`
(mode `0755`), created and managed by systemd using `RuntimeDirectory`. The JSON
snapshot is world-readable (mode `0644`), and the lock file is private to root
(mode `0600`). Network counter history is held in memory and is
not read back from the JSON snapshot.



### Top-level structure

The cache has three top-level keys:

``` json
{
  "schema_version": 1,
  "collector": {},
  "metrics": {}
}
```

-   `schema_version`: cache format version; currently `2`.
-   `collector`: metadata about the running collector.
-   `metrics`: dictionary keyed by stable dotted metric identifiers.

The full structure is defined by `telemetry-schema.json`.

### JSON versus SQLite

JSON remains the storage backend for this release. Compact serialization and
one batched atomic replacement per scheduler tick are intended to keep the
small snapshot inexpensive for simple readers such as Fastfetch. SQLite will
be considered only after profiling shows meaningful serialization, parsing, or
write overhead at realistic metric counts; no arbitrary size-based migration
threshold is enabled yet.


### Metric record fields

| Field | Meaning |
|---|---|
| `value` | Latest successful value; can be `null` when a source does not provide a supported value |
| `unit` | Unit defined by the collector registry |
| `collected_at` | Local-time ISO 8601 timestamp of the last successful collection |
| `timestamp_epoch` | Unix timestamp of the last successful collection |
| `configured_interval_ms` | Refresh interval configured for the job |
| `queue_wait_ms` | Time the job waited in the executor queue before a worker began it |
| `execution_duration_ms` | Time spent executing the collector function in its worker thread |
| `collection_duration_ms` | Compatibility alias for `execution_duration_ms` |
| `source` | Job ID that produced the metric |
| `stale` | Whether the most recent attempt failed |
| `error` | `null` on success, otherwise the latest recorded error |
| `last_attempt_at` | Timestamp of a failed attempt; present when applicable |


The collector metadata includes:

| Field | Meaning |
|---|---|
| `name` | `system-telemetry` |
| `version` | Collector software version |
| `pid` | Main collector process ID |
| `hostname` | System hostname |
| `started_at` | Collector startup time |
| `config_path` | Configuration file used |
| `updated_at` | Most recent cache update time |


### Atomic writes

The supervisor serializes the complete cache to a temporary file in the
cache directory, flushes the file object, and then replaces the target
file with `os.replace()`. The replacement is atomic when the temporary
file and target are on the same filesystem, so readers do not observe a
partially written JSON document. The implementation intentionally does
not call `fsync()`; the cache is ephemeral runtime state and is rebuilt
after reboot.

### Failure handling

-   A collector exception is captured from its `Future` and recorded as
    a job failure.
-   At its deadline, a job is marked stale and any eventual late result
    is discarded. A running thread cannot be force-terminated; it keeps
    its worker slot until the collector returns.
-   A result with unexpected metric IDs or units is rejected.
-   On failure, the previous value is retained when available, `stale`
    becomes `true`, and `error` describes the failure.
-   A later successful collection replaces the record and clears the
    error/stale state.
-   A process lock prevents a second collector instance from using the
    same lock path concurrently.

### Schema validation

The runtime `--check-config` command validates configuration and
registry consistency. To validate a generated cache against the JSON
Schema separately, install the Python `jsonschema` package and run:

``` fish
python3 -c '
import json
from pathlib import Path
from jsonschema import validate

base = Path("/etc/system-telemetry")
cache = Path("/run/system-telemetry/metrics.json")

schema = json.loads((base / "telemetry-schema.json").read_text())
data = json.loads(cache.read_text())
validate(instance=data, schema=schema)
print("Cache schema validation: PASSED")
'
```

------------------------------------------------------------------------

## Adding a collector

A new collector is added without modifying the generic scheduler. The
extension consists of:

1.  A function in a collector module.
2.  An entry in the explicit registry and its output definitions.
3.  A unique job in `telemetry-config.json`.

The configuration schema is intentionally generic, so a new job ID does
not require a schema change.

### 1. Implement a collector function

Create or extend a module under `collectors/`. A collector function
receives a settings dictionary and returns a dictionary whose keys are
metric IDs.

Illustrative example:

``` python
from .common import metric

def collect_example(settings):
    value = 123
    return {
        "example.value": metric(value, "units")
    }
```

The function should:

-   Return promptly or use bounded subprocess calls.
-   Use `settings["timeout_ms"]` for subprocess timeouts.
-   Return exactly the metric IDs declared in the registry for that
    function.
-   Return each metric using the shared `metric(value, unit)` helper or
    an equivalent dictionary.
-   Avoid writing to the cache; the supervisor is the only cache writer.

### 2. Register the function and outputs

In `helpers/registry.py`, import the module and add the same fully
qualified function name to both mappings:

``` python
FUNCTIONS = {
    # Existing functions...
    "example.collect_example": example.collect_example,
}

OUTPUTS = {
    # Existing functions...
    "example.collect_example": {
        "example.value": "units"
    },
}
```

`FUNCTIONS` maps the configuration function name to the Python callable.
`OUTPUTS` declares the exact metric IDs and units the function is
expected to return.

The two mappings must contain identical function-name sets. Metric IDs
must be valid dotted identifiers and units must be non-empty strings.

### 3. Add a job to the configuration

Add one new job with a unique job ID and a function not already used by
another configured job:

``` json
"example_job": {
  "enabled": true,
  "function": "example.collect_example",
  "interval_ms": 5000,
  "timeout_ms": 1000
}
```

The new function may be registered before it is configured. Every
configured job must resolve to a registered function, but unused
registered functions are allowed.

### 4. Validate before relying on it

Compile the changed Python files:

``` fish
python3 -m py_compile \
    /usr/lib/system-telemetry/telemetry.py \
    /usr/lib/system-telemetry/collectors/example.py \
    /usr/lib/system-telemetry/helpers/registry.py
```

Validate the configuration:

``` fish
python3 /usr/lib/system-telemetry/telemetry.py --check-config
```

If the service is running, a valid job addition is picked up by
configuration hot reload. Watch the journal:

``` fish
journalctl -u system-telemetry.service -f
```

Then verify that the new metric appears in the cache:

``` fish
jq '.metrics["example.value"]' /run/system-telemetry/metrics.json
```

For production changes, test new collectors with a temporary
configuration and cache first. Do not point an experimental collector at
the production cache until its outputs, failure behavior, and timeout
behavior have been verified.

------------------------------------------------------------------------

## Performance and gaming considerations

System Telemetry is designed to do short, periodic collection work
rather than continuously poll hardware.

The supplied schedule uses:

-   5-second intervals for CPU utilization, GPU dynamic metrics, dynamic memory
    metrics, and network counters.
-   600 seconds for static CPU information.
-   30 seconds for NVMe temperature.
-   600 seconds for static GPU and physical memory information.
-   600 seconds for NVMe SMART health information.

The scheduler sleeps between checks. Hardware collection happens in a
bounded thread pool; most collectors spend much of their time waiting
for system interfaces or external utilities. Threads avoid the startup,
interpreter initialization, and IPC overhead of creating a process for
every collection. The worker count limits concurrent jobs; it does not
reserve CPU cores.

The service's actual impact depends on hardware, drivers, utility
startup costs, and configuration. Measure it on the target machine
rather than assuming a fixed overhead. Useful commands include:

``` fish
# Main process and service resource accounting
systemctl show system-telemetry.service \
    -p CPUUsageNS \
    -p MemoryCurrent \
    -p MemoryPeak \
    -p TasksCurrent

# Processes currently in the service cgroup
systemd-cgls --unit=system-telemetry.service

# Main process CPU samples (does not include worker CPU)
pidstat -u -p (systemctl show system-telemetry.service -p MainPID --value) 1
```

`CPUUsageNS` is the service cgroup's aggregate CPU time and is more
appropriate than monitoring only the main PID when assessing total
service CPU consumption. `pidstat` on the main PID measures only the
scheduler process.

For gaming systems, avoid unnecessarily short intervals and avoid adding
expensive hardware queries without a clear consumer requirement. The
supplied configuration is a conservative starting point; verify the
effect of any schedule changes under your own workload.

------------------------------------------------------------------------

## Troubleshooting

### Configuration check fails

Run:

``` fish
python3 /usr/lib/system-telemetry/telemetry.py --check-config
```

Check that:

-   The JSON syntax is valid.
-   Every job has a valid ID.
-   Every function exists in both registry mappings.
-   No configured function is used by two jobs.
-   Intervals and timeouts are within their allowed ranges.
-   Every registered function has non-empty output definitions.

### Service fails to start

Inspect status and logs:

``` fish
systemctl status system-telemetry.service
journalctl -u system-telemetry.service -n 100 --no-pager
```

Also verify the unit path and its absolute paths:

``` fish
ls -l /etc/systemd/system/system-telemetry.service
systemd-analyze verify /etc/systemd/system/system-telemetry.service
```

After editing a unit:

``` fish
systemctl daemon-reload
systemctl restart system-telemetry.service
```

### CPU sensor metric is null or unavailable

Inspect the generic sensor catalogue:

```sh
sensors -j
jq -r '.metrics["sensors.readings"].value | keys[]' \
  /run/system-telemetry/metrics.json
jq '.metrics["cpu.sensor_status"].value' \
  /run/system-telemetry/metrics.json
```

Copy the complete identifier from `sensors.readings` into the matching
`global.cpu_sensors` setting. For power sources, configure the `sensor`,
`sensor-type`, and `unit` explicitly. An energy counter is converted to
average watts from two readings separated by `global.cpu_power_sample_ms`;
a wattage source is converted directly from one reading. A wrong unit or
type can produce incorrect results, so verify the source's documented unit.
If no CPU sensors are configured, `cpu_dynamic` does not invoke `sensors -j`.

### GPU metrics are stale or null

NVIDIA GPU telemetry requires the NVIDIA driver library and the `pynvml`
Python module. Check that the service interpreter can import the binding and
that NVML can initialize:

```sh
/usr/bin/python3 -c 'import pynvml; pynvml.nvmlInit(); print(pynvml.nvmlSystemGetDriverVersion()); pynvml.nvmlShutdown()'
ldconfig -p | grep libnvidia-ml.so.1
```

Run the standalone diagnostic harness from the source checkout:

```sh
python3 tools/test_nvml.py --pretty
```

The harness reports per-query durations and raw NVML values alongside sysfs/hwmon readings. It also compares the available NVML memory-info API variants with a device-specific `nvidia-smi` query, including reserved memory fields where exposed. Use it to compare NVML temperatures, power, clocks, utilization, VRAM and fan readings against the available hardware sensor sources before changing metric mappings. It is installed under `/usr/lib/system-telemetry/tools/test_nvml.py` as well.

Individual NVML metrics may remain null when the GPU or driver does not support
the corresponding query. Check the per-metric NVML errors in the harness and
compare available readings with sysfs/hwmon and the driver's diagnostic tools.
For optional hotspot/VRAM temperature fallback, inspect the LACT dynamic API
without calling `device_info`:

```sh
sudo python3 tools/test_lact.py --pci-bus-id 0000:01:00.0 --pretty
```

Use the exact keys from `device_stats_temperature_keys` in `global.gpu_sensors`.
Check that `lactd` is running and that the service account can access
`global.lact_socket`. If LACT is unavailable, only the configured fallback
metrics remain null; the regular NVML metrics are independent of it.

### NVMe temperature is stale

Check the configured controller name and sysfs paths:

``` fish
ls -l /sys/class/nvme/
find /sys/class/nvme/nvme0/device -path '*/hwmon/*/temp1_input' -print
```

Update `nvme_sysfs_name` if the controller is not `nvme0`.

### NVMe health is stale

Test the SMART log command as root:

``` fish
nvme log smart /dev/nvme0 --output-format=json
```

Check that `nvme-cli` is installed, the controller is visible under
`/sys/class/nvme`, and the system service has access to its device node.
Inspect `disk.controllers.value.errors` for per-device command failures.

### A metric is missing

A metric may not appear until its job has completed successfully at
least once. Check:

``` fish
journalctl -u system-telemetry.service -n 100 --no-pager
jq '.metrics' /run/system-telemetry/metrics.json
```

Confirm that the job is enabled and that its function/output definitions
are present in the registry.

### A metric is stale but still has a value

This is intentional failure behavior. The collector retains the last
successful value, marks the metric stale, and records the latest error.
Consumers should display the value as stale rather than treating it as a
current reading.

### Another collector instance is already running

The collector uses a file lock. Check the service and running processes:

``` fish
systemctl status system-telemetry.service
pgrep -af 'system-telemetry/telemetry.py'
```

Do not delete the lock file to force a second instance while the
original process may still be running. Stop or investigate the existing
instance first.

### Inspect resource use

``` fish
systemctl show system-telemetry.service \
    -p CPUUsageNS \
    -p MemoryCurrent \
    -p MemoryPeak \
    -p TasksCurrent
```

Remember that `CPUUsageNS` is aggregate service CPU time, while a
process monitor aimed only at the main PID excludes worker CPU time.

------------------------------------------------------------------------

## Uninstallation

Run the included script:

```sh
sudo ./uninstall.sh
```

Run it from the repository checkout. It stops and disables the system service,
removes the systemd unit, reloads systemd, and deletes:

- `/etc/system-telemetry/` (configuration and schemas)
- `/run/system-telemetry/` (metrics cache and lock)
- `/usr/lib/system-telemetry/` (the project itself)

**This removes your configuration and collected cache too.** Copy either directory elsewhere first if you want to keep it.

------------------------------------------------------------------------

## Version and compatibility

-   Collector version: `2.7.0`
-   Configuration version: `4`
-   Cache schema version: `2`
-   Job scheduling model: one configured job maps to one unique
    registered function, interval class, interval, and timeout. Static and
    dynamic interval policies are user-configurable under `global.interval_limits`.
-   Execution model: bounded `ThreadPoolExecutor` with one future per
    active job. `graphics_static` launches a one-shot Python subprocess so
    graphics driver/compiler libraries are released when discovery finishes.
-   Timeout behavior: metrics are marked stale at the deadline. Ordinary
    in-process collectors cannot be force-killed and retain their slot until
    they return; the graphics subprocess is terminated as a process group on
    timeout. Late results are discarded.
-   Cache ownership: the central scheduler is the sole writer.
