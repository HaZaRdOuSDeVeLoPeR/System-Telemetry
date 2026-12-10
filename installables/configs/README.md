These are the default runtime configuration and JSON schemas.

The configuration format is version 4. It uses `gpu_static`, `gpu_dynamic`, and
`graphics_static`; GPU telemetry uses direct NVML (`pynvml`) plus sysfs/hwmon.
LACT is optional and is queried through its read-only dynamic stats API only
when exact fallback temperature keys or the optional GPU voltage key are
configured. `device_info` is never called by the collector. `nvidia-smi` is not
used. GPU board power and cumulative energy are collected directly through
NVML.

The installer always replaces the runtime configuration with the shipped
version-4 default. Save custom settings separately before installing if you
want to retain them.

The optional `global.memory_sensors.temperature` setting accepts the exact
flattened `lm-sensors` identifier for a RAM temperature sensor. It defaults
to an empty object, so RAM temperature collection does not invoke `sensors -j`
unless explicitly configured. See the main documentation for the full setup.

The required global `interval_limits` setting lets users adjust the accepted
interval range for registered static and dynamic jobs. The shipped defaults
are 300000 ms minimum with no maximum for static jobs, and 500–60000 ms for
dynamic jobs. Set a class's `max_ms` to `null` for no upper bound. Configuration
version 4 requires this setting.

NVMe telemetry is split into `nvme_dynamic` (temperature and since-boot
read/write totals, refreshed every 30 seconds) and `nvme_static` (SMART health
and lifetime counters, refreshed every 10 minutes). The since-boot baseline
is stored under `/var/lib/system-telemetry` and is keyed to the current kernel
boot ID, so it survives service restarts and resets on reboot.
