#!/bin/sh
# Install or upgrade the system-wide System Telemetry service.
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
INSTALL_DIR=/usr/lib/system-telemetry
CONFIG_DIR=/etc/system-telemetry
UNIT_DIR=/etc/systemd/system
UNIT_FILE="$UNIT_DIR/system-telemetry.service"

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this installer as root: sudo $0" >&2
    exit 1
fi
for required in telemetry.py collectors installables/configs/telemetry-config.json installables/configs/telemetry-config.schema.json installables/configs/telemetry-schema.json installables/service/system-telemetry.service; do
    [ -e "$SCRIPT_DIR/$required" ] || { echo "Missing package component: $required" >&2; exit 1; }
done
[ -x /usr/bin/python3 ] || { echo "/usr/bin/python3 is required." >&2; exit 1; }
/usr/bin/python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' || {
    echo "Python 3.10 or newer is required." >&2; exit 1;
}
command -v systemctl >/dev/null 2>&1 || { echo "systemctl is required." >&2; exit 1; }

install -d -m 0755 "$INSTALL_DIR" "$CONFIG_DIR" "$UNIT_DIR"
# Preserve administrator configuration across upgrades.
if [ ! -f "$CONFIG_DIR/telemetry-config.json" ]; then
    install -m 0644 "$SCRIPT_DIR/installables/configs/telemetry-config.json" "$CONFIG_DIR/telemetry-config.json"
    echo "Installed default configuration."
else
    echo "Keeping existing configuration."
fi
# Migrate only the previous built-in runtime paths; preserve custom paths.
/usr/bin/python3 - "$CONFIG_DIR/telemetry-config.json" <<'PYCONFIG'
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

path = Path(sys.argv[1])
config = json.loads(path.read_text())
global_config = config.setdefault("global", {})
migrations = {
    "/tmp/system-telemetry/metrics.json": "/run/system-telemetry/metrics.json",
    "/tmp/system-telemetry/collector.lock": "/run/system-telemetry/collector.lock",
}
changed = False
for key, new_value in (("cache_path", "/run/system-telemetry/metrics.json"),
                       ("lock_path", "/run/system-telemetry/collector.lock")):
    old_value = global_config.get(key)
    if old_value in migrations:
        global_config[key] = new_value
        changed = True
if changed:
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(config, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            os.fchmod(stream.fileno(), stat.S_IMODE(path.stat().st_mode))
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    print("Migrated default runtime paths from /tmp to /run.")
PYCONFIG
install -m 0644 "$SCRIPT_DIR/installables/configs/telemetry-config.schema.json" "$CONFIG_DIR/telemetry-config.schema.json"
install -m 0644 "$SCRIPT_DIR/installables/configs/telemetry-schema.json" "$CONFIG_DIR/telemetry-schema.json"
rm -rf "$INSTALL_DIR/collectors"
cp -R "$SCRIPT_DIR/collectors" "$INSTALL_DIR/"
chown -R root:root "$INSTALL_DIR"
find "$INSTALL_DIR/collectors" -type d -exec chmod 0755 {} +
find "$INSTALL_DIR/collectors" -type f -name '*.py' -exec chmod 0644 {} +
install -m 0644 "$SCRIPT_DIR/telemetry.py" "$INSTALL_DIR/telemetry.py"
install -m 0644 "$SCRIPT_DIR/README.md" "$INSTALL_DIR/README.md"
install -m 0755 "$SCRIPT_DIR/uninstall.sh" "$INSTALL_DIR/uninstall.sh"
install -m 0644 "$SCRIPT_DIR/installables/service/system-telemetry.service" "$UNIT_FILE"
# Remove the obsolete /tmp cleanup exclusion from earlier releases.
rm -f /etc/tmpfiles.d/system-telemetry.conf

/usr/bin/python3 "$INSTALL_DIR/telemetry.py" --config "$CONFIG_DIR/telemetry-config.json" --check-config
systemctl daemon-reload
systemctl enable --now system-telemetry.service
systemctl restart system-telemetry.service
if ! systemctl is-active --quiet system-telemetry.service; then
    systemctl --no-pager --full status system-telemetry.service || true
    echo "Service failed. Inspect: journalctl -u system-telemetry -n 100" >&2
    exit 1
fi
echo "System Telemetry installed and active."
echo "Program: /usr/lib/system-telemetry"
echo "Config:  /etc/system-telemetry/telemetry-config.json"
echo "Cache:   /run/system-telemetry/metrics.json (world-readable)"
rm -rf /tmp/system-telemetry
