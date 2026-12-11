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
       /     |      \
    cpu    memory   disk JSON caches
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

The scheduler is the only cache writer. `CacheManager` serializes each device document to a uniquely named temporary file in the same directory, flushes the userspace stream, applies the target mode, and calls `os.replace()`. The rename is atomic because the temporary and destination files share a filesystem. `fsync()` is intentionally omitted: this guarantees atomic visibility, not persistence through sudden power loss. A failed collection marks the affected metrics stale but does not erase the last successful metric value or its collection timestamp.

## 5. Collection source policy

Source selection is an implementation-time research workflow, not a runtime fallback chain. For each metric, investigate device files first, then ioctl, native shared libraries, and CLI utilities. Select and document exactly one source for that metric. The unified `collectors/cpu.py`, `collectors/memory.py`, and `collectors/disk.py` modules preserve the collection algorithms and metric catalogue of the original CPU, memory, and NVMe integrations while executing synchronously under the new central scheduler. There is one registered entry point per device module; no parallel collection implementation or device-owned scheduler is used. See [SOURCE_SELECTION.md](docs/SOURCE_SELECTION.md) for the metric-by-metric decisions.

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

## 7. Installation and service

`install.sh` installs the program under `/usr/lib/system-telemetry`, replaces the configuration tree under `/etc/system-telemetry`, installs one systemd unit, and enables the service. The service creates `/run/system-telemetry` through `RuntimeDirectory` and starts at boot. The installer performs a clean replacement of the installed program and shipped configuration. Back up `/etc/system-telemetry` before upgrading if you have customized job settings; restore or merge those settings into the new device configuration files after installation.

The service currently runs as root to support hardware interfaces. systemd filesystem protections are enabled, with a narrowly scoped writable exception for the SMN sysfs mailbox. `RuntimeDirectoryPreserve=yes` retains the cache when the service stops or is uninstalled, but `/run` is volatile and the cache is cleared at reboot. The sandbox policy will need to be revisited as additional device interfaces are introduced; do not assume the current `ReadOnlyPaths` policy is sufficient for every future collector.

## 8. Validation and limitations

Run configuration validation with `python telemetry.py --check-config` and unit tests with `python -m unittest discover -s tests -v`.

Current limitations:

- No live configuration reload.
- GPU, network, graphics, and general motherboard collectors remain future integrations.
- CPU utilization, energy-derived power, and DRAM bandwidth require successive samples before rates can be published.
- Ryzen SMU/UMC register decoding is generation-specific; the current implementation targets the Raphael layout used by this machine.
- Thread-mode timeouts cannot forcibly terminate a blocked Python thread.
- Cache atomic replacement does not call `fsync()`; it guarantees atomic visibility, not persistence through sudden power loss.
- Hardware availability and metric coverage are intentionally machine-specific.
