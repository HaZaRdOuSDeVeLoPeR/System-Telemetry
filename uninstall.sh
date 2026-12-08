#!/bin/sh
# Remove the system-wide System Telemetry service, configuration, and runtime cache.
set -eu

if [ "$(id -u)" -ne 0 ]; then
    echo "Run the uninstaller as root: sudo $0" >&2
    exit 1
fi

systemctl disable --now system-telemetry.service 2>/dev/null || true
rm -f /etc/systemd/system/system-telemetry.service
systemctl daemon-reload 2>/dev/null || true
systemctl reset-failed system-telemetry.service 2>/dev/null || true

rm -rf /usr/lib/system-telemetry /etc/system-telemetry /run/system-telemetry
echo "System Telemetry service, program, configuration, and runtime cache removed."
