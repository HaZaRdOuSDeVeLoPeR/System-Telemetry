These are the default runtime configuration and JSON schemas.

`install.sh` installs the configuration only when `/etc/system-telemetry/telemetry-config.json`
does not already exist. Existing runtime configuration is preserved, but is not migrated
between releases. For a clean release replacement, run `uninstall.sh` from the old
repository checkout and then `install.sh` from the new one; back up and restore any
custom configuration you want to retain.
