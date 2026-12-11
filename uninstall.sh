#!/usr/bin/env bash
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run as root: sudo $0" >&2; exit 1; }
systemctl disable --now system-telemetry.service 2>/dev/null || true
rm -f /etc/systemd/system/system-telemetry.service
systemctl daemon-reload
rm -rf /usr/lib/system-telemetry
# Configuration is preserved. RuntimeDirectoryPreserve=yes keeps the cache
# for the remainder of this boot; /run is volatile and is cleared at reboot.
echo "System-Telemetry service removed."
echo "Configuration preserved: /etc/system-telemetry"
echo "Runtime cache retained for this boot: /run/system-telemetry"
echo
echo "To remove configuration files, run 'sudo rm -rf /etc/system-telemetry'"
