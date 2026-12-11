#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
[[ $EUID -eq 0 ]] || { echo "Run as root: sudo $0" >&2; exit 1; }

INSTALL_DIR=/usr/lib/system-telemetry
CONFIG_DIR=/etc/system-telemetry
UNIT_FILE=/etc/systemd/system/system-telemetry.service
PYTHON=/usr/bin/python3

# Validate the complete source tree before touching the current installation.
for required in \
    "$ROOT/telemetry.py" \
    "$ROOT/README.md" \
    "$ROOT/DOCUMENTATION.md" \
    "$ROOT/CHANGELOG.md" \
    "$ROOT/LICENSE" \
    "$ROOT/systemd/system-telemetry.service" \
    "$ROOT/config/scheduler.json"; do
    [[ -f "$required" ]] || { echo "Missing required project file: $required" >&2; exit 1; }
done
[[ -d "$ROOT/core" && -n "$(find "$ROOT/core" -maxdepth 1 -type f -name '*.py' -print -quit)" ]] || {
    echo "Missing core Python modules." >&2; exit 1;
}
[[ -d "$ROOT/collectors" && -n "$(find "$ROOT/collectors" -maxdepth 1 -type f -name '*.py' -print -quit)" ]] || {
    echo "Missing collector Python modules." >&2; exit 1;
}
[[ -d "$ROOT/config/devices" ]] || { echo "Missing device configurations." >&2; exit 1; }
shopt -s nullglob
DEVICE_CONFIGS=("$ROOT"/config/devices/*.json)
(( ${#DEVICE_CONFIGS[@]} > 0 )) || { echo "No device configuration files found." >&2; exit 1; }
[[ -x "$PYTHON" ]] || { echo "$PYTHON is required." >&2; exit 1; }
command -v systemctl >/dev/null 2>&1 || { echo "systemctl is required." >&2; exit 1; }

# Reject malformed configuration before removing the installed configuration.
"$PYTHON" -m json.tool "$ROOT/config/scheduler.json" >/dev/null
for source in "${DEVICE_CONFIGS[@]}"; do
    "$PYTHON" -m json.tool "$source" >/dev/null
done
# Validate the actual configuration and import all built-in collectors before
# stopping the current service or replacing its installation.
"$PYTHON" "$ROOT/telemetry.py" --config-dir "$ROOT/config" --check-config

# This is an intentional clean replacement: no old code or configuration is retained.
if systemctl is-active --quiet system-telemetry.service; then
    systemctl stop system-telemetry.service
fi
rm -rf -- "$INSTALL_DIR" "$CONFIG_DIR"
install -d -m 0755 \
    "$INSTALL_DIR/core" \
    "$INSTALL_DIR/collectors" \
    "$INSTALL_DIR/docs" \
    "$CONFIG_DIR/devices" \
    "$(dirname "$UNIT_FILE")"

# Install the complete runtime and project documentation under /usr/lib.
install -m 0755 "$ROOT/telemetry.py" "$INSTALL_DIR/telemetry.py"
install -m 0644 "$ROOT"/core/*.py "$INSTALL_DIR/core/"
install -m 0644 "$ROOT"/collectors/*.py "$INSTALL_DIR/collectors/"
install -m 0644 \
    "$ROOT/README.md" \
    "$ROOT/DOCUMENTATION.md" \
    "$ROOT/CHANGELOG.md" \
    "$ROOT/LICENSE" \
    "$INSTALL_DIR/"
if compgen -G "$ROOT/docs/*.md" >/dev/null; then
    install -m 0644 "$ROOT"/docs/*.md "$INSTALL_DIR/docs/"
fi

# Install every shipped configuration under /etc, replacing the old set entirely.
install -m 0644 "$ROOT/config/scheduler.json" "$CONFIG_DIR/scheduler.json"
for source in "${DEVICE_CONFIGS[@]}"; do
    install -m 0644 "$source" "$CONFIG_DIR/devices/$(basename "$source")"
done

install -m 0644 "$ROOT/systemd/system-telemetry.service" "$UNIT_FILE"
systemctl daemon-reload
systemctl enable --now system-telemetry.service

echo "System-Telemetry installed."
echo
echo "Runtime: $INSTALL_DIR"
echo "Configuration: $CONFIG_DIR"
echo "Telemetry Cache: /run/system-telemetry/"
