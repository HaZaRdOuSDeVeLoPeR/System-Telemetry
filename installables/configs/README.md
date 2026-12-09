These are the default runtime configuration and JSON schemas.

The configuration format is version 3. It uses `gpu_static`, `gpu_dynamic`, and
`graphics_static`; GPU telemetry uses direct NVML (`pynvml`) plus sysfs/hwmon.
LACT is optional and is queried through its read-only dynamic stats API only
when exact fallback temperature keys or the optional GPU voltage key are
configured. `device_info` is never called by the collector. `nvidia-smi` is not
used. GPU board power and cumulative energy are collected directly through
NVML.

The installer preserves a version-3 runtime configuration. If it finds an older
configuration, it creates a timestamped backup and installs the new version-3
default configuration. Review the backup if you need to restore custom settings.
