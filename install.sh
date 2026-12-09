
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
[ -d "$SCRIPT_DIR/helpers" ] || { echo "Missing helpers directory." >&2; exit 1; }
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
if ! /usr/bin/python3 -c 'import pynvml' >/dev/null 2>&1; then
    echo "Warning: pynvml is unavailable to /usr/bin/python3; NVIDIA GPU metrics will be unavailable." >&2
    echo "Install the nvidia-ml-py distribution for the service Python interpreter." >&2
fi
command -v systemctl >/dev/null 2>&1 || { echo "systemctl is required." >&2; exit 1; }

install -d -m 0755 "$INSTALL_DIR" "$CONFIG_DIR" "$(dirname "$UNIT_FILE")"

# Preserve a valid configuration in the current format. Back up older or
# malformed configurations before installing the current default. Refuse to
# downgrade a configuration from a newer release.
CONFIG_FILE="$CONFIG_DIR/telemetry-config.json"
if [ -f "$CONFIG_FILE" ]; then
    if existing_version=$(/usr/bin/python3 -c '
import json, sys
with open(sys.argv[1], encoding="utf-8") as stream:
    value = json.load(stream).get("version")
if type(value) is not int:
    raise SystemExit(2)
print(value)
' "$CONFIG_FILE" 2>/dev/null); then
        case "$existing_version" in
            3)
                echo "Preserving existing version-3 configuration"
                ;;
            0|1|2)
                backup="$CONFIG_FILE.backup.$(date +%Y%m%d%H%M%S)"
                cp -p "$CONFIG_FILE" "$backup"
                install -m 0644 "$SCRIPT_DIR/installables/configs/telemetry-config.json" "$CONFIG_FILE"
                echo "Backed up older configuration to $backup"
                ;;
            *)
                echo "Unsupported configuration version $existing_version; refusing to overwrite $CONFIG_FILE" >&2
                exit 1
                ;;
        esac
    else
        backup="$CONFIG_FILE.backup.$(date +%Y%m%d%H%M%S)"
        cp -p "$CONFIG_FILE" "$backup"
        install -m 0644 "$SCRIPT_DIR/installables/configs/telemetry-config.json" "$CONFIG_FILE"
        echo "Backed up malformed configuration to $backup"
    fi
else
    install -m 0644 "$SCRIPT_DIR/installables/configs/telemetry-config.json" "$CONFIG_FILE"
    echo "Installed default configuration"
fi

# Install configuration and cache schemas.
install -m 0644 "$SCRIPT_DIR/installables/configs/telemetry-config.schema.json" \
    "$CONFIG_DIR/telemetry-config.schema.json"
install -m 0644 "$SCRIPT_DIR/installables/configs/telemetry-schema.json" \
    "$CONFIG_DIR/telemetry-schema.json"
echo "Installed cache configuration and schemas"

# Install application, collectors and helpers.
rm -rf "$INSTALL_DIR/collectors"
rm -rf "$INSTALL_DIR/helpers"
cp -R "$SCRIPT_DIR/collectors" "$INSTALL_DIR/"
cp -R "$SCRIPT_DIR/helpers" "$INSTALL_DIR/"
chown -R root:root "$INSTALL_DIR"
find "$INSTALL_DIR/collectors" -type d -exec chmod 0755 {} +
find "$INSTALL_DIR/helpers" -type d -exec chmod 0755 {} +
find "$INSTALL_DIR/collectors" -type f -name '*.py' -exec chmod 0644 {} +
find "$INSTALL_DIR/helpers" -type f -name '*.py' -exec chmod 0644 {} +

install -m 0644 "$SCRIPT_DIR/telemetry.py" "$INSTALL_DIR/telemetry.py"
[ ! -f "$SCRIPT_DIR/requirements.txt" ] || install -m 0644 "$SCRIPT_DIR/requirements.txt" "$INSTALL_DIR/requirements.txt"
if [ -d "$SCRIPT_DIR/tools" ]; then
    rm -rf "$INSTALL_DIR/tools"
    cp -R "$SCRIPT_DIR/tools" "$INSTALL_DIR/tools"
    find "$INSTALL_DIR/tools" -type d -exec chmod 0755 {} +
    find "$INSTALL_DIR/tools" -type f -name '*.py' -exec chmod 0755 {} +
fi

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
