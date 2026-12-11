#!/usr/bin/env bash
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run as root: sudo $0" >&2; exit 1; }
systemctl disable --now system-telemetry.service 2>/dev/null || true
rm -f /etc/systemd/system/system-telemetry.service
systemctl daemon-reload
rm -rf /usr/lib/system-telemetry
# Configuration and runtime cache are intentionally preserved.
echo "System-Telemetry service removed."
echo "Configuration and runtime cache preserved."
echo
echo "To remove configuration files, run 'sudo rm -rf /etc/system-telemetry'"
