# Changelogs

## v2.7.0 - Released 

- Refactor NVMe collection into `nvme_dynamic` and `nvme_static`, matching the CPU, GPU, and memory job naming convention while preserving existing `disk.*` metric IDs.
- Add read/write volume since boot using NVMe SMART data-unit counters and a boot-ID-scoped baseline persisted under `/var/lib/system-telemetry`.

## v2.6.0 - Released Wednesday 09 December 2026 10:28:29 PM IST

- Expand memory telemetry with detailed RAM and swap accounting, utilization, Linux memory pressure (PSI), and per-device zram compression statistics.
- Add opt-in RAM temperature collection using an exact configured `lm-sensors` identifier; leave sensor polling disabled by default.
- Keep physical RAM capacity in the static memory job; collect swap capacity and all other runtime memory metrics dynamically.
- Add strict registry validation for runtime-discovered PSI and zram metric IDs, including cleanup when optional sources disappear.

## v2.5.0 - Released Wednesday 09 December 2026 01:13:16 PM IST

- **GPU telemetry overhaul:** Replaced general LACT polling and `nvidia-smi` dependencies with direct NVML access, adding GPU temperatures, clocks, power, energy, memory, fan RPM, encoder/decoder utilization, PCIe throughput and throttle telemetry.
- **Graphics telemetry consolidation:** Merged GPU identity, graphics API and video capabilities into `graphics_static`, using direct Vulkan, OpenGL, EGL and OpenCL library queries. Removed duplicate GPU inventory.
- **Optional LACT integration:** Retained LACT only for configured GPU hotspot, VRAM temperature and core-voltage readings. Removed its systemd dependency.
- **Improved GPU detection:** Added shared NVML lifecycle and device handling, native NVML fallbacks, PCI sysfs integration and improved memory accounting.
- **Configuration v4:** Retain configurable GPU sensor mappings and add user-configurable static/dynamic interval policies with explicit collector classification and validation.
- **Graphics memory isolation:** Run `graphics_static` in a disposable subprocess so graphics-driver allocations are released after discovery; enforce process-group cleanup on timeout and validate worker output.
- **Installer and testing improvements:** Install the shipped default configuration consistently and restrict default pytest discovery to automated tests.
- **Documentation and cleanup:** Updated metric definitions, project documentation, installation files and diagnostic tools.

## 2.4.0 - Released Tuesday 08 December 2026 05:33:12 PM IST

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
