# System-Telemetry

A machine-focused, Linux system-wide hardware telemetry service. The scheduler owns all jobs and dispatches lightweight collectors through one bounded thread pool. Jobs marked `process` run in supervised subprocesses with a separately configured global concurrency limit.

## Current implementation

CPU, memory, and NVMe-backed disk telemetry are implemented in one unified module per device. Their collection algorithms are migrated from the original System-Telemetry-Telegraf integrations. The central scheduler exclusively owns job timing, execution, subprocess supervision, and cache publication. GPU, network, graphics, and broader motherboard integrations remain planned.

## Quick start

```bash
python telemetry.py --check-config
python telemetry.py --list-collectors
sudo ./install.sh
```

The service runs as root because some hardware interfaces require elevated access. It publishes world-readable JSON snapshots under `/run/system-telemetry/`:

- `cpu-telemetry.json`
- `memory-telemetry.json`
- `disk-telemetry.json`

Each cache is replaced atomically. Consumers see either the previous complete JSON document or the new complete document, never a partially written file.

## Configuration

`config/scheduler.json` controls global execution limits and cache location. Each file under `config/devices/` owns only that device's job enablement, interval, timeout, priority, execution override, and collector settings. Per-device worker pools are not supported. Optional scheduler diagnostics are configured globally with `"diagnostics": {"enabled": false}` in `config/scheduler.json`; when enabled, details are stored in `diagnostics.json`, separate from device telemetry.

## Development

```bash
python -m unittest discover -s tests -v
```

Use Git patches for incremental implementation updates. See [DOCUMENTATION.md](DOCUMENTATION.md) for architecture and current limitations, and [docs/SOURCE_SELECTION.md](docs/SOURCE_SELECTION.md) for the selected source of each implemented metric.
