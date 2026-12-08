`system-telemetry.service` is installed as a system unit at `/etc/systemd/system/`
and runs once per machine as root so hardware collectors can access privileged
interfaces without `sudo`. Its configuration lives in `/etc/system-telemetry/`.

The collector writes its compact JSON snapshot to `/run/system-telemetry/metrics.json`
with mode `0644` inside a `0755` directory, making the telemetry readable by all local users. Depending on enabled
jobs, the cache may contain local network addresses, DNS information, public IP
results, hardware identifiers, and device-health data; review this before
using the service on a multi-user system. The lock file is mode `0600`. systemd creates this path with `RuntimeDirectory=system-telemetry`. `PrivateTmp`
is intentionally disabled because Fastfetch and other user processes must see the
same cache.
