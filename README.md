# System Telemetry

**System Telemetry** is a lightweight, system-wide Linux telemetry collector. It gathers hardware and operating-system metrics in the background and publishes them as a single JSON cache for tools such as Fastfetch and other local consumers.

The collector centralizes collection: consumers read the cache instead of independently polling hardware interfaces or launching the same utilities.

## Features

- Static and dynamic CPU telemetry, including identity, cache topology, utilization, frequency, and explicitly configured temperature, voltage, and power sensors
- NVIDIA GPU telemetry through direct NVML access (`pynvml`) with sysfs/hwmon supplementation and optional LACT temperature fallback
- Detailed RAM and swap telemetry, optional RAM temperature, memory pressure (PSI), and per-device zram statistics
- NVMe temperature, SMART health, lifetime I/O and since-boot read/write totals
- General sensor readings through `lm-sensors`
- Static graphics API-version and video capability inventory
- Network interface inventory, counters, addressing, Wi-Fi and optional public-IP information
- Configurable collection intervals, timeouts, and jobs, with user-adjustable static/dynamic interval policies
- Isolated graphics capability discovery in a short-lived subprocess to release graphics-driver memory after each scan
- A compact, atomically replaced JSON cache

## Requirements

| Requirement | Details |
| --- | --- |
| Operating system | Linux with `/proc` and `/sys` |
| Python | 3.10 or newer; `nvidia-ml-py` is required for NVIDIA GPU telemetry |
| Service manager | systemd |
| Installation | Root privileges |
| Optional utilities | Install only those needed for the metrics you want; see [Optional hardware and system utilities](DOCUMENTATION.md#optional-hardware-and-system-utilities) |

## Quick start

Clone or download the repository, review the configuration defaults, and install:

```sh
sudo ./install.sh
```

Check the service and validate the installed configuration:

```sh
systemctl status system-telemetry.service
python3 /usr/lib/system-telemetry/telemetry.py --check-config
python3 /usr/lib/system-telemetry/telemetry.py --list-jobs
```

The collector publishes its cache at:

```text
/run/system-telemetry/metrics.json
```

For example, read CPU utilization with `jq`:

```sh
jq -r '.metrics["cpu.utilization_pct"].value' \
  /run/system-telemetry/metrics.json
```

## Configuration and usage

The runtime configuration is `/etc/system-telemetry/telemetry-config.json`. Collection jobs, intervals, timeouts, optional collectors, cache fields, and service management are covered in the [documentation](DOCUMENTATION.md).

## Documentation

- **[DOCUMENTATION.md](DOCUMENTATION.md)** — installation, dependencies, configuration, service management, cache format, metric catalogue, collector development, performance, and troubleshooting.
- **[CHANGELOG.md](CHANGELOG.md)** — release history and notable changes.
- **[CONTRIBUTING.md](CONTRIBUTING.md)** — contribution guidance.

## Privacy note

The cache is stored under `/run/system-telemetry/` and is world-readable by default. Depending on enabled jobs and configuration, it can contain local network addresses, DNS information, public IP results, hardware identifiers, and device-health data. Review the network-related settings before deploying on a multi-user machine. The documentation describes the available privacy controls.

## Project status

- **Current release:** `2.7.0`
- **Configuration format:** `4`
- **Cache schema:** `2`

System Telemetry is intended for Linux systems using systemd. Optional hardware interfaces and utilities determine which metrics are available; their absence should not prevent unrelated collectors from running.
