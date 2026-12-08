# Changelog

## 2.3.1 - Released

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
