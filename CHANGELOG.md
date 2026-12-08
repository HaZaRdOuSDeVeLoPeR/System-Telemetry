## Unreleased

- Expand static GPU telemetry with useful identity, VRAM type/vendor, VBIOS, and power-limit metadata from LACT; optional metadata remains null when unavailable.
- Move the current GPU power limit to dynamic telemetry; retain supported minimum, maximum, and default limits in static telemetry.
- Remove the redundant raw GPU device snapshot and narrow supplementary GPU sensors to primary temperature readings.

# Changelog

## 2.4.0 - Tuesday 08 December 2026 05:33:12 PM IST

- Replace the separate CPU temperature, utilization, and cache-size jobs with `cpu_static` and `cpu_dynamic`.
- Add generic CPU identity, topology, cache-capacity, frequency-limit, current-frequency, and utilization metrics.
- Make CPU temperature, voltage, and power sensor readings explicitly configurable by exact lm-sensors identifiers; remove automatic chip/label guessing.
- Support explicitly typed CPU power sources: convert configured energy counters to average watts using consecutive samples, or normalize instantaneous wattage readings using the configured unit.
- Add `cpu_power_sample_ms` so energy-based power uses two readings from one configured sampling window, independently of the `cpu_dynamic` publication interval.
- Run CPU utilization and configured sensor sampling concurrently in lightweight threads, avoiding additive sampling delays.
- Add configuration format version 2 with validation for typed CPU power sensor definitions.
- Omit unconfigured optional CPU sensor metrics and remove their old cache records after a successful configuration change.
- Keep generic `sensors_readings` independent and optionally disable it to avoid its separate `sensors -j` invocation.
- Add `telemetry.py --list-jobs` to show configured jobs and registered collector functions.
- Simplify installation and uninstallation scripts; release replacement is an explicit uninstall/install cycle without automatic configuration migration.

## 2.3.1 - Released Tuesday 08 December 2026 01:45:36 PM IST

- Add an optional `Wants=lactd.service` dependency without ordering System Telemetry after LACT, avoiding a circular dependency with LACT's `After=multi-user.target` ordering.
- Move the volatile telemetry cache and lock from `/tmp` to `/run/system-telemetry`.
- Let systemd create and manage the runtime directory with `RuntimeDirectory`.
- Migrate the built-in `/tmp` paths in existing configurations during upgrades while preserving custom paths.
- Replace NVIDIA-specific dynamic GPU polling with LACT daemon Unix-socket API queries.
- Reuse one LACT socket connection for sequential requests within each GPU collection; keep sessions isolated per worker and reconnect on subsequent collections after daemon restarts.
- Report collector queue wait and execution duration separately while retaining `collection_duration_ms` as an execution-time compatibility field.
- Publish LACT GPU temperature/sensor data, fan RPM, voltage, and multi-GPU snapshots.
- Keep lm-sensors for CPU and general system sensor readings.

## 2.3.0 - UnReleased

- Move from a per-user systemd unit to a machine-wide system service.
- Publish the runtime cache under `/tmp/system-telemetry`; JSON is globally readable.
- Keep network counter history in memory instead of reading it from the cache.
- Serialize compact JSON and batch cache replacements once per scheduler tick.
- Remove file and directory `fsync()` calls for ephemeral runtime state.
- Replace `smartctl` with `nvme-cli` JSON SMART log collection and discover NVMe controllers.
- Add broad lm-sensors readings and additional NVIDIA dynamic telemetry.
- Add public-repository hygiene, tests, and CI.
