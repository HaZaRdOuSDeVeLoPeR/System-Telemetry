`system-telemetry.service` is a system-wide systemd unit. It runs the collector
as root and has no dependency on LACT or any GPU telemetry daemon. NVIDIA GPU
telemetry is obtained directly through NVML via the `pynvml` Python module.

The collector publishes its compact JSON snapshot at
`/run/system-telemetry/metrics.json`; the runtime directory is created by
systemd. `PrivateTmp` remains disabled so local consumers can read the same
cache path.
