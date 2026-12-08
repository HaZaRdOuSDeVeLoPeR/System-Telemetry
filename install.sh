
#!/bin/sh
# Install or refresh the system-wide System Telemetry service.
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
INSTALL_DIR=/usr/lib/system-telemetry
CONFIG_DIR=/etc/system-telemetry
UNIT_FILE=/etc/systemd/system/system-telemetry.service

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this installer as root: sudo $0" >&2
    exit 1
fi

[ -f "$SCRIPT_DIR/telemetry.py" ] || { echo "Missing telemetry.py." >&2; exit 1; }
[ -d "$SCRIPT_DIR/collectors" ] || { echo "Missing collectors directory." >&2; exit 1; }
[ -f "$SCRIPT_DIR/README.md" ] || { echo "Missing README.md." >&2; exit 1; }
[ -f "$SCRIPT_DIR/DOCUMENTATION.md" ] || { echo "Missing DOCUMENTATION.md." >&2; exit 1; }

[ -f "$SCRIPT_DIR/installables/configs/telemetry-config.json" ] || {
    echo "Missing default configuration." >&2; exit 1;
}
[ -f "$SCRIPT_DIR/installables/configs/telemetry-config.schema.json" ] || {
    echo "Missing configuration schema." >&2; exit 1;
}
[ -f "$SCRIPT_DIR/installables/configs/telemetry-schema.json" ] || {
    echo "Missing cache schema." >&2; exit 1;
}
[ -f "$SCRIPT_DIR/installables/service/system-telemetry.service" ] || {
    echo "Missing systemd service unit." >&2; exit 1;
}

[ -x /usr/bin/python3 ] || { echo "/usr/bin/python3 is required." >&2; exit 1; }
/usr/bin/python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' || {
    echo "Python 3.10 or newer is required." >&2
    exit 1
}
command -v systemctl >/dev/null 2>&1 || { echo "systemctl is required." >&2; exit 1; }

install -d -m 0755 "$INSTALL_DIR" "$CONFIG_DIR" "$(dirname "$UNIT_FILE")"

# Keep an existing administrator configuration; a clean install receives defaults.
if [ ! -f "$CONFIG_DIR/telemetry-config.json" ]; then
    install -m 0644 "$SCRIPT_DIR/installables/configs/telemetry-config.json" \
        "$CONFIG_DIR/telemetry-config.json"
    echo "Installed default configuration."
else
    echo "Keeping existing configuration."
fi

# Install configuration and cache schemas.
install -m 0644 "$SCRIPT_DIR/installables/configs/telemetry-config.schema.json" \
    "$CONFIG_DIR/telemetry-config.schema.json"
install -m 0644 "$SCRIPT_DIR/installables/configs/telemetry-schema.json" \
    "$CONFIG_DIR/telemetry-schema.json"

# Install application and collectors.
rm -rf "$INSTALL_DIR/collectors"
cp -R "$SCRIPT_DIR/collectors" "$INSTALL_DIR/"
chown -R root:root "$INSTALL_DIR"
find "$INSTALL_DIR/collectors" -type d -exec chmod 0755 {} +
find "$INSTALL_DIR/collectors" -type f -name '*.py' -exec chmod 0644 {} +

install -m 0644 "$SCRIPT_DIR/telemetry.py" "$INSTALL_DIR/telemetry.py"

# Install project documentation.
install -m 0644 "$SCRIPT_DIR/README.md" "$INSTALL_DIR/README.md"
install -m 0644 "$SCRIPT_DIR/DOCUMENTATION.md" "$INSTALL_DIR/DOCUMENTATION.md"

# Install systemd service unit.
install -m 0644 "$SCRIPT_DIR/installables/service/system-telemetry.service" "$UNIT_FILE"

# Validate the installed configuration before starting the service.
/usr/bin/python3 "$INSTALL_DIR/telemetry.py" \
    --config "$CONFIG_DIR/telemetry-config.json" --check-config

systemctl daemon-reload
systemctl enable system-telemetry.service

if systemctl is-active --quiet system-telemetry.service; then
    systemctl restart system-telemetry.service
else
    systemctl start system-telemetry.service
fi

if ! systemctl is-active --quiet system-telemetry.service; then
    systemctl --no-pager --full status system-telemetry.service || true
    echo "Service failed. Inspect: journalctl -u system-telemetry -n 100" >&2
    exit 1
fi

echo "System Telemetry installed and active."
echo "Program:       /usr/lib/system-telemetry"
echo "README:        /usr/lib/system-telemetry/README.md"
echo "Documentation: /usr/lib/system-telemetry/DOCUMENTATION.md"
echo "Config:        /etc/system-telemetry/telemetry-config.json"
echo "Cache:         /run/system-telemetry/metrics.json (world-readable)"
