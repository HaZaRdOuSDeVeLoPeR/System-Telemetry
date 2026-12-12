# System-Telemetry

A machine-focused, Linux system-wide hardware telemetry service. The scheduler owns all jobs and dispatches lightweight collectors through one bounded thread pool. Jobs marked `process` run in supervised subprocesses with a separately configured global concurrency limit.

## Current implementation

CPU, memory, NVMe-backed disk, NVIDIA GPU, graphics-stack, and development-tool telemetry are implemented as unified collectors. GPU telemetry includes NVML metrics, NVAPI core/hotspot and six VRAM-chip temperatures, and scalar PCIe topology/sensor-status metrics. Graphics inventory probes Vulkan, headless EGL/OpenGL, OpenCL, VA-API, and FFmpeg encoder/decoder capabilities in a disposable subprocess. Development inventory records versions and executable paths for a curated set of compilers, runtimes, build tools, editors, and container tools using bounded version-only commands in the shared thread pool. The central scheduler exclusively owns job timing, execution, subprocess supervision, and cache publication.

## Quick start

```bash
python telemetry.py --check-config
python telemetry.py --list-collectors
sudo ./install.sh
```

The installer performs a clean replacement of `/usr/lib/system-telemetry` and `/etc/system-telemetry`. Back up customized configuration before upgrading; the shipped device configuration files replace the existing set.

The service runs as root because some hardware interfaces require elevated access. It publishes world-readable JSON snapshots under `/run/system-telemetry/`:

- `cpu-telemetry.json`
- `memory-telemetry.json`
- `disk-telemetry.json`
- `gpu-telemetry.json`
- `graphics-telemetry.json`
- `development-telemetry.json`

Each cache is replaced atomically. Consumers see either the previous complete JSON document or the new complete document, never a partially written file. The full memory-controller snapshot, including UMC timings and PM-table values, is collected hourly; the six PM-table voltage/clock readings are also refreshed independently every three seconds.

## Configuration

`config/scheduler.json` controls global execution limits and cache location. Each file under `config/devices/` owns only that device's job enablement, interval, timeout, priority, execution override, and collector settings. Per-device worker pools are not supported. Optional scheduler diagnostics are configured globally with `"diagnostics": {"enabled": false}` in `config/scheduler.json`; when enabled, details are stored in `diagnostics.json`, separate from device telemetry.

## Development

```bash
python -m unittest discover -s tests -v
```

Use Git patches for incremental implementation updates. See [DOCUMENTATION.md](DOCUMENTATION.md) for architecture and current limitations, and [docs/SOURCE_SELECTION.md](docs/SOURCE_SELECTION.md) for the selected source of each implemented metric.
